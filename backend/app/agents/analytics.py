from itertools import combinations

from app.schemas.strategy import AnalyticsSnapshot, PerformanceComparison, PerformanceReport, VideoPerformance

MIN_ENGAGED_VIEWS = 100
MIN_GROUP_VIDEOS = 3
COMPARISON_METRICS = ("averageViewPercentage", "averageViewDuration", "likes", "comments", "shares")
RETENTION_GAPS = {"averageViewPercentage": 5, "averageViewDuration": 2}


def assess_video(snapshot: AnalyticsSnapshot, **editorial) -> VideoPerformance:
    limitations = []
    if snapshot.visibility != "public":
        limitations.append("Audience comparisons require a public video.")
    if snapshot.visibility == "public" and not snapshot.first_week:
        limitations.append("The first-week reporting window has not stabilized.")
    if snapshot.status not in {"available", "partial"}:
        limitations.append("YouTube has supplied no usable report rows.")
    engaged = snapshot.metrics.get("engagedViews")
    if engaged is None or engaged < MIN_ENGAGED_VIEWS:
        limitations.append(f"Audience comparisons require at least {MIN_ENGAGED_VIEWS} reported engaged views.")
    eligible = not limitations
    if snapshot.missing_metrics:
        limitations.append("Missing metrics are excluded from comparisons.")
    return VideoPerformance(snapshot=snapshot, eligible=eligible, limitations=limitations, **editorial)


def duration_band(seconds: float | None) -> str | None:
    if seconds is None or seconds <= 0:
        return None
    if seconds < 40:
        return "under 40 seconds"
    if seconds < 60:
        return "40 to under 60 seconds"
    return "60 seconds or more"


def analyze(videos: list[VideoPerformance], *, source="youtube", reason: str | None = None) -> PerformanceReport:
    comparisons = []
    core_dimensions = ("topic_family", "hook_style", "duration", "visual_style")
    extra_dimensions = ("narration_pacing", "title_style", "description_style", "publishing_window")
    comparisons_enabled = (*core_dimensions, *(name for name in extra_dimensions if any(getattr(video, name) for video in videos)))
    for dimension in comparisons_enabled:
        for metric in COMPARISON_METRICS:
            grouped = {}
            for video in videos:
                label = duration_band(video.duration_seconds) if dimension == "duration" else getattr(video, dimension)
                value = video.snapshot.metrics.get(metric)
                if video.eligible and label and value is not None:
                    key = label.casefold() if dimension == "topic_family" else label
                    grouped.setdefault(key, []).append((video.snapshot.id, value, video.snapshot.metrics["engagedViews"]))
            groups = {label: [record[0] for record in samples] for label, samples in grouped.items()}
            qualified = sorted(label for label, ids in groups.items() if len(ids) >= MIN_GROUP_VIDEOS)
            if len(qualified) < 2:
                comparisons.append(PerformanceComparison(
                    dimension=dimension, metric=metric, groups=groups, status="insufficient", reason="fewer_than_two_qualified_groups",
                ))
                continue
            for left, right in combinations(qualified, 2):
                exposure = [sample[2] for label in (left, right) for sample in grouped[label]]
                if metric not in RETENTION_GAPS and max(exposure) > 2 * min(exposure):
                    comparisons.append(PerformanceComparison(
                        dimension=dimension, metric=metric, groups={left: groups[left], right: groups[right]},
                        status="insufficient", reason="different_engaged_view_exposure",
                    ))
                    continue
                low, high = sorted((left, right), key=lambda label: min(sample[1] for sample in grouped[label]))
                ceiling = max(sample[1] for sample in grouped[low])
                floor = min(sample[1] for sample in grouped[high])
                separated = floor > ceiling and floor >= ceiling + RETENTION_GAPS.get(metric, 1)
                comparisons.append(PerformanceComparison(
                    dimension=dimension, metric=metric, groups={left: groups[left], right: groups[right]},
                    status="observed" if separated else "overlapping",
                    reason=None if separated else "overlapping_or_small_difference",
                    higher_group=high if separated else None, lower_group=low if separated else None,
                ))
    return PerformanceReport(source=source, videos=videos, comparisons=comparisons, reason=reason)


def observed_winner(report: PerformanceReport, dimension: str) -> str | None:
    if report.source != "youtube":
        return None
    observations = [
        item for item in report.comparisons if item.dimension == dimension
        and item.metric == "averageViewPercentage" and item.status == "observed"
    ]
    winners = {item.higher_group for item in observations} - {item.lower_group for item in observations}
    return winners.pop() if len(winners) == 1 else None
