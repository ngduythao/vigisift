"""ByteTrack: follow detected objects from frame to frame, through occlusion.

Adapted from ByteTrack (https://github.com/ifzhang/ByteTrack, yolox/tracker/), MIT License,
Copyright (c) 2021 Yifu Zhang. The algorithm and its thresholds are kept as published; the
changes are only what this project needs: one file; numpy in place of torch, cython_bbox and
scipy; track ids from the caller instead of a process-wide counter; removed tracks not kept.

One step is added from OC-SORT (https://github.com/noahcao/OC_SORT, MIT License, Copyright
(c) 2022 Jinkun Cao), its observation-centric recovery: a confident detection left unmatched
is tried against each unmatched track's LAST SEEN box. A person who stood still while hidden
reappears where they were seen, not where the filter drifted to. And like OC-SORT, a lost track
isn't dropped for overlapping a visible one (see the end of `update`).

ByteTrack's idea: confident detections start and continue tracks; faint ones (a person half
hidden behind another scores low) can only continue a track, so a partly hidden person keeps
their ID without faint false boxes starting new ones. A Kalman filter predicts where each
track moves while it's unseen, and a lost track is kept `track_buffer` frames to be re-found.
"""

from collections.abc import Callable
from enum import IntEnum
from typing import Any

import lap
import numpy as np

FloatArray = np.ndarray[Any, np.dtype[np.float64]]


class TrackState(IntEnum):
    NEW = 0
    TRACKED = 1
    LOST = 2
    REMOVED = 3


class KalmanFilter:
    """Constant-velocity Kalman filter over (centre x, centre y, aspect ratio, height)."""

    def __init__(self) -> None:
        ndim, dt = 4, 1.0
        self._motion_mat = np.eye(2 * ndim, 2 * ndim)
        for i in range(ndim):
            self._motion_mat[i, ndim + i] = dt
        self._update_mat = np.eye(ndim, 2 * ndim)
        # Uncertainty relative to the box height, as published.
        self._std_weight_position = 1.0 / 20
        self._std_weight_velocity = 1.0 / 160

    def initiate(self, measurement: FloatArray) -> tuple[FloatArray, FloatArray]:
        mean = np.r_[measurement, np.zeros_like(measurement)]
        h = measurement[3]
        std = [
            2 * self._std_weight_position * h,
            2 * self._std_weight_position * h,
            1e-2,
            2 * self._std_weight_position * h,
            10 * self._std_weight_velocity * h,
            10 * self._std_weight_velocity * h,
            1e-5,
            10 * self._std_weight_velocity * h,
        ]
        return mean, np.diag(np.square(std))

    def predict(self, mean: FloatArray, covariance: FloatArray) -> tuple[FloatArray, FloatArray]:
        h = mean[3]
        std_pos = [self._std_weight_position * h, self._std_weight_position * h, 1e-2]
        std_pos.append(self._std_weight_position * h)
        std_vel = [self._std_weight_velocity * h, self._std_weight_velocity * h, 1e-5]
        std_vel.append(self._std_weight_velocity * h)
        motion_cov = np.diag(np.square(np.r_[std_pos, std_vel]))
        mean = np.dot(mean, self._motion_mat.T)
        covariance = (
            np.linalg.multi_dot((self._motion_mat, covariance, self._motion_mat.T)) + motion_cov
        )
        return mean, covariance

    def project(self, mean: FloatArray, covariance: FloatArray) -> tuple[FloatArray, FloatArray]:
        h = mean[3]
        std = [self._std_weight_position * h, self._std_weight_position * h, 1e-1]
        std.append(self._std_weight_position * h)
        innovation_cov = np.diag(np.square(std))
        projected = np.linalg.multi_dot((self._update_mat, covariance, self._update_mat.T))
        return np.dot(self._update_mat, mean), projected + innovation_cov

    def update(
        self, mean: FloatArray, covariance: FloatArray, measurement: FloatArray
    ) -> tuple[FloatArray, FloatArray]:
        projected_mean, projected_cov = self.project(mean, covariance)
        # K = P Hᵀ S⁻¹, solved directly (the original uses a Cholesky solve from scipy).
        kalman_gain = np.linalg.solve(projected_cov, np.dot(covariance, self._update_mat.T).T).T
        innovation = measurement - projected_mean
        new_mean = mean + np.dot(innovation, kalman_gain.T)
        new_covariance = covariance - np.linalg.multi_dot(
            (kalman_gain, projected_cov, kalman_gain.T)
        )
        return new_mean, new_covariance


class STrack:
    """One followed object: its Kalman state, latest score and the detection it came from."""

    def __init__(self, tlwh: FloatArray, score: float, data: Any = None) -> None:
        self._tlwh = np.asarray(tlwh, dtype=np.float64)
        self.kalman_filter: KalmanFilter | None = None
        self.mean: FloatArray | None = None
        self.covariance: FloatArray | None = None
        self.is_activated = False
        self.score = score
        self.data = data
        self.tracklet_len = 0
        self.track_id = 0
        self.state = TrackState.NEW
        self.frame_id = 0
        self.start_frame = 0
        # The last detection matched to this track (OC-SORT's recovery step), as x1, y1, x2, y2.
        self.last_observation = self.tlbr

    def predict(self) -> None:
        assert self.kalman_filter and self.mean is not None and self.covariance is not None
        mean_state = self.mean.copy()
        if self.state != TrackState.TRACKED:
            mean_state[7] = 0
        self.mean, self.covariance = self.kalman_filter.predict(mean_state, self.covariance)

    def activate(self, kalman_filter: KalmanFilter, frame_id: int, track_id: int) -> None:
        self.kalman_filter = kalman_filter
        self.track_id = track_id
        self.mean, self.covariance = kalman_filter.initiate(self.tlwh_to_xyah(self._tlwh))
        self.tracklet_len = 0
        self.state = TrackState.TRACKED
        if frame_id == 1:
            self.is_activated = True
        self.frame_id = frame_id
        self.start_frame = frame_id

    def re_activate(self, new_track: "STrack", frame_id: int) -> None:
        self._update_state(new_track)
        self.tracklet_len = 0
        self.frame_id = frame_id

    def update(self, new_track: "STrack", frame_id: int) -> None:
        self.frame_id = frame_id
        self.tracklet_len += 1
        self._update_state(new_track)

    def _update_state(self, new_track: "STrack") -> None:
        assert self.kalman_filter and self.mean is not None and self.covariance is not None
        self.mean, self.covariance = self.kalman_filter.update(
            self.mean, self.covariance, self.tlwh_to_xyah(new_track.tlwh)
        )
        self.state = TrackState.TRACKED
        self.is_activated = True
        self.score = new_track.score
        self.data = new_track.data
        self.last_observation = new_track.tlbr

    @property
    def end_frame(self) -> int:
        return self.frame_id

    @property
    def tlwh(self) -> FloatArray:
        """(top-left x, top-left y, width, height), from the filter once it has state."""
        if self.mean is None:
            return self._tlwh.copy()
        ret = self.mean[:4].copy()
        ret[2] *= ret[3]
        ret[:2] -= ret[2:] / 2
        return ret

    @property
    def tlbr(self) -> FloatArray:
        ret = self.tlwh.copy()
        ret[2:] += ret[:2]
        return ret

    @staticmethod
    def tlwh_to_xyah(tlwh: FloatArray) -> FloatArray:
        ret = np.asarray(tlwh, dtype=np.float64).copy()
        ret[:2] += ret[2:] / 2
        ret[2] /= ret[3]
        return ret


class BYTETracker:
    """
    `track_thresh`: detections at or above it are confident; from 0.1 to it, faint. New tracks
    need `track_thresh + 0.1`. `track_buffer`: frames a lost track is kept, at 30 frames a
    second (scaled to `frame_rate`).
    """

    def __init__(
        self,
        track_thresh: float = 0.5,
        match_thresh: float = 0.8,
        track_buffer: int = 30,
        frame_rate: float = 30,
        next_id: Callable[[], int] | None = None,
    ) -> None:
        self.tracked_stracks: list[STrack] = []
        self.lost_stracks: list[STrack] = []
        self.removed_stracks: list[STrack] = []
        self.frame_id = 0
        self.track_thresh = track_thresh
        self.match_thresh = match_thresh
        self.det_thresh = track_thresh + 0.1
        self.max_time_lost = int(frame_rate / 30.0 * track_buffer)
        self.kalman_filter = KalmanFilter()
        counter = iter(range(1, 1 << 62))
        self._next_id = next_id or (lambda: next(counter))

    def update(self, tlbrs: FloatArray, scores: FloatArray, data: list[Any]) -> list[STrack]:
        """One frame's detections (boxes as x1, y1, x2, y2); returns the tracks shown now."""
        self.frame_id += 1
        activated_stracks: list[STrack] = []
        refind_stracks: list[STrack] = []
        lost_stracks: list[STrack] = []
        removed_stracks: list[STrack] = []

        remain = scores > self.track_thresh
        second = np.logical_and(scores > 0.1, scores < self.track_thresh)
        detections = [
            STrack(_tlbr_to_tlwh(b), float(s), d)
            for b, s, d, keep in zip(tlbrs, scores, data, remain, strict=True)
            if keep
        ]
        detections_second = [
            STrack(_tlbr_to_tlwh(b), float(s), d)
            for b, s, d, keep in zip(tlbrs, scores, data, second, strict=True)
            if keep
        ]

        unconfirmed = [t for t in self.tracked_stracks if not t.is_activated]
        tracked_stracks = [t for t in self.tracked_stracks if t.is_activated]

        # First association, with the confident detections.
        strack_pool = joint_stracks(tracked_stracks, self.lost_stracks)
        for track in strack_pool:
            track.predict()
        dists = fuse_score(iou_distance(strack_pool, detections), detections)
        matches, u_track, u_detection = linear_assignment(dists, self.match_thresh)
        for itracked, idet in matches:
            track, det = strack_pool[itracked], detections[idet]
            if track.state == TrackState.TRACKED:
                track.update(det, self.frame_id)
                activated_stracks.append(track)
            else:
                track.re_activate(det, self.frame_id)
                refind_stracks.append(track)

        # Second association: tracks still unmatched against the faint detections.
        r_tracked = [strack_pool[i] for i in u_track if strack_pool[i].state == TrackState.TRACKED]
        still_lost = [strack_pool[i] for i in u_track if strack_pool[i].state != TrackState.TRACKED]
        dists = iou_distance(r_tracked, detections_second)
        matches, u_r_tracked, _ = linear_assignment(dists, 0.5)
        for itracked, idet in matches:
            track, det = r_tracked[itracked], detections_second[idet]
            if track.state == TrackState.TRACKED:
                track.update(det, self.frame_id)
                activated_stracks.append(track)
            else:
                track.re_activate(det, self.frame_id)
                refind_stracks.append(track)

        # OC-SORT's recovery: confident leftovers against the unmatched tracks' last seen boxes,
        # IoU at least 0.3 (OC-SORT's iou_threshold).
        leftover_tracks = [r_tracked[i] for i in u_r_tracked] + still_lost
        leftover_dets = [detections[i] for i in u_detection]
        dists = 1 - ious(
            [t.last_observation for t in leftover_tracks], [d.tlbr for d in leftover_dets]
        )
        matches, u_leftover, u_leftover_det = linear_assignment(dists, 0.7)
        for itracked, idet in matches:
            track, det = leftover_tracks[itracked], leftover_dets[idet]
            if track.state == TrackState.TRACKED:
                track.update(det, self.frame_id)
                activated_stracks.append(track)
            else:
                track.re_activate(det, self.frame_id)
                refind_stracks.append(track)
        u_detection = [u_detection[i] for i in u_leftover_det]

        for it in u_leftover:
            track = leftover_tracks[it]
            if track.state == TrackState.TRACKED:
                track.state = TrackState.LOST
                lost_stracks.append(track)

        # Unconfirmed tracks (seen in one frame only) against the confident leftovers.
        detections = [detections[i] for i in u_detection]
        dists = fuse_score(iou_distance(unconfirmed, detections), detections)
        matches, u_unconfirmed, u_detection = linear_assignment(dists, 0.7)
        for itracked, idet in matches:
            unconfirmed[itracked].update(detections[idet], self.frame_id)
            activated_stracks.append(unconfirmed[itracked])
        for it in u_unconfirmed:
            track = unconfirmed[it]
            track.state = TrackState.REMOVED
            removed_stracks.append(track)

        # New tracks, only from detections confident enough.
        for inew in u_detection:
            track = detections[inew]
            if track.score < self.det_thresh:
                continue
            track.activate(self.kalman_filter, self.frame_id, self._next_id())
            activated_stracks.append(track)

        for track in self.lost_stracks:
            if self.frame_id - track.end_frame > self.max_time_lost:
                track.state = TrackState.REMOVED
                removed_stracks.append(track)

        self.tracked_stracks = [t for t in self.tracked_stracks if t.state == TrackState.TRACKED]
        self.tracked_stracks = joint_stracks(self.tracked_stracks, activated_stracks)
        self.tracked_stracks = joint_stracks(self.tracked_stracks, refind_stracks)
        self.lost_stracks = sub_stracks(self.lost_stracks, self.tracked_stracks)
        self.lost_stracks.extend(lost_stracks)
        self.lost_stracks = sub_stracks(self.lost_stracks, self.removed_stracks)
        # The original keeps every removed track forever; only the ids are needed.
        self.removed_stracks = removed_stracks
        # ByteTrack also drops a lost track whose predicted box overlaps a visible one, as a
        # duplicate. That is exactly a person hidden behind the one walking past them, so the
        # step is left out, as OC-SORT does: the hidden person is found again when they step out.
        return [t for t in self.tracked_stracks if t.is_activated]


def _tlbr_to_tlwh(tlbr: FloatArray) -> FloatArray:
    ret = np.asarray(tlbr, dtype=np.float64).copy()
    ret[2:] -= ret[:2]
    return ret


def joint_stracks(a: list[STrack], b: list[STrack]) -> list[STrack]:
    seen = {t.track_id for t in a}
    result = list(a)
    for track in b:
        if track.track_id not in seen:
            seen.add(track.track_id)
            result.append(track)
    return result


def sub_stracks(a: list[STrack], b: list[STrack]) -> list[STrack]:
    remove = {t.track_id for t in b}
    return [t for t in a if t.track_id not in remove]


def linear_assignment(
    cost_matrix: FloatArray, thresh: float
) -> tuple[list[tuple[int, int]], list[int], list[int]]:
    rows, columns = cost_matrix.shape
    if cost_matrix.size == 0:
        return [], list(range(rows)), list(range(columns))
    _, x, y = lap.lapjv(cost_matrix, extend_cost=True, cost_limit=thresh)
    matches = [(i, int(j)) for i, j in enumerate(x) if j >= 0]
    return matches, [i for i in range(rows) if x[i] < 0], [j for j in range(columns) if y[j] < 0]


def ious(atlbrs: list[FloatArray], btlbrs: list[FloatArray]) -> FloatArray:
    if not atlbrs or not btlbrs:
        return np.zeros((len(atlbrs), len(btlbrs)), dtype=np.float64)
    a = np.asarray(atlbrs, dtype=np.float64)[:, None, :]
    b = np.asarray(btlbrs, dtype=np.float64)[None, :, :]
    w = np.clip(np.minimum(a[..., 2], b[..., 2]) - np.maximum(a[..., 0], b[..., 0]), 0, None)
    h = np.clip(np.minimum(a[..., 3], b[..., 3]) - np.maximum(a[..., 1], b[..., 1]), 0, None)
    inter = w * h
    area_a = (a[..., 2] - a[..., 0]) * (a[..., 3] - a[..., 1])
    area_b = (b[..., 2] - b[..., 0]) * (b[..., 3] - b[..., 1])
    union = area_a + area_b - inter
    result: FloatArray = np.where(union > 0, inter / np.where(union > 0, union, 1), 0.0)
    return result


def iou_distance(a: list[STrack], b: list[STrack]) -> FloatArray:
    return 1 - ious([t.tlbr for t in a], [t.tlbr for t in b])


def fuse_score(cost_matrix: FloatArray, detections: list[STrack]) -> FloatArray:
    if cost_matrix.size == 0:
        return cost_matrix
    scores = np.array([d.score for d in detections])[None, :]
    fused: FloatArray = 1 - (1 - cost_matrix) * scores
    return fused
