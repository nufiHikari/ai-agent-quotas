#include "presentation.h"

namespace aiq {

int GroupLowestPercent(const QuotaGroup& group) {
  if (!group.error.empty()) {
    return -1;
  }
  int lowest = -1;
  for (const QuotaWindow& window : group.windows) {
    if (window.percent < 0) {
      continue;
    }
    if (lowest < 0 || window.percent < lowest) {
      lowest = window.percent;
    }
  }
  return lowest;
}

Presentation BuildPresentation(const Snapshot& snapshot, std::int64_t now_ms,
                               bool force_stale) {
  Presentation result;
  result.hidden = !snapshot.valid || !snapshot.visible;

  int derived_lowest = -1;
  bool derived_errors = false;
  for (const QuotaGroup& group : snapshot.groups) {
    if (!group.error.empty()) {
      derived_errors = true;
    }
    const int group_lowest = GroupLowestPercent(group);
    if (group_lowest >= 0 &&
        (derived_lowest < 0 || group_lowest < derived_lowest)) {
      derived_lowest = group_lowest;
    }
  }
  result.lowest_percent =
      snapshot.summary_present ? snapshot.lowest_percent : derived_lowest;
  result.has_errors = snapshot.summary_present ? snapshot.has_errors : derived_errors;
  const int lowest = result.lowest_percent;

  const std::int64_t stale_after_ms =
      static_cast<std::int64_t>(snapshot.stale_after_seconds) * 1000;
  const bool timed_stale =
      snapshot.updated_ms > 0 && stale_after_ms > 0 && now_ms > snapshot.updated_ms &&
      (now_ms - snapshot.updated_ms) > stale_after_ms;
  result.stale = snapshot.stale || force_stale || timed_stale;

  if (result.hidden) {
    result.severity = Severity::Unknown;
    return result;
  }

  if (lowest < 0) {
    result.label = result.stale ? L"AI \u2026 !" : L"AI \u2026";
    result.severity = (result.has_errors || result.stale) ? Severity::Warning
                                                         : Severity::Unknown;
    return result;
  }

  result.label = L"AI " + std::to_wstring(lowest) + L"%";
  if (result.stale) {
    result.label += L" !";
  }

  if (lowest < 10) {
    result.severity = Severity::Critical;
  } else if (lowest < 25 || result.has_errors || result.stale) {
    result.severity = Severity::Warning;
  } else {
    result.severity = Severity::Normal;
  }
  return result;
}

std::wstring FormatUpdated(const Snapshot& snapshot) {
  if (snapshot.updated_ms <= 0 || snapshot.updated_text.empty()) {
    return L"never";
  }
  return snapshot.updated_text;
}

}  // namespace aiq
