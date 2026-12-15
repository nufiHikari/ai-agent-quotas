#pragma once

#include "snapshot.h"

#include <cstdint>
#include <string>

namespace aiq {

enum class Severity {
  Unknown,
  Normal,
  Warning,
  Critical,
};

struct Presentation {
  bool hidden = true;
  int lowest_percent = -1;
  bool has_errors = false;
  bool stale = false;
  Severity severity = Severity::Unknown;
  std::wstring label;
};

// Lowest displayed percent for an error-free group, or -1 when none exists.
int GroupLowestPercent(const QuotaGroup& group);

// Applies the warning thresholds (<10 critical, <25 warning, >=25 normal) and
// derives the taskbar label.  ``now_ms`` is only used for time-based staleness.
Presentation BuildPresentation(const Snapshot& snapshot, std::int64_t now_ms,
                               bool force_stale = false);

std::wstring FormatUpdated(const Snapshot& snapshot);

}  // namespace aiq
