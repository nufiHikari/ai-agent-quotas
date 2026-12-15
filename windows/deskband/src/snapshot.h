#pragma once

#include <cstddef>
#include <cstdint>
#include <string>
#include <vector>

namespace aiq {

inline constexpr int kSnapshotVersion = 1;
inline constexpr std::size_t kMaxSnapshotBytes = 64 * 1024;

// These bounds mirror windows/host/quota_snapshot.py.
inline constexpr std::size_t kMaxGroups = 5;
inline constexpr std::size_t kMaxWindowsPerGroup = 4;
inline constexpr std::size_t kMaxDetails = 2;
inline constexpr std::size_t kMaxTitleUnits = 64;
inline constexpr std::size_t kMaxErrorUnits = 160;
inline constexpr std::size_t kMaxLabelUnits = 24;
inline constexpr std::size_t kMaxResetUnits = 64;
inline constexpr std::size_t kMaxDetailUnits = 80;
inline constexpr std::size_t kMaxNoticeUnits = 160;
inline constexpr std::size_t kMaxUpdatedTextUnits = 32;

struct QuotaWindow {
  std::wstring label;
  int percent = 0;
  std::wstring reset;
};

struct QuotaGroup {
  std::wstring title;
  std::wstring error;
  std::vector<std::wstring> details;
  std::vector<QuotaWindow> windows;
};

struct Snapshot {
  bool valid = false;
  bool visible = false;
  std::int64_t updated_ms = 0;
  std::wstring updated_text;
  std::int64_t attempt_ms = 0;
  bool stale = false;
  int stale_after_seconds = 900;
  std::wstring notice;
  // Top-level summary computed by the host over all providers/windows before
  // the bounded display list is truncated.  When absent (legacy/test input),
  // presentation derives the same values from ``groups``.
  bool summary_present = false;
  int lowest_percent = -1;
  bool has_errors = false;
  std::vector<QuotaGroup> groups;
};

// Parses the display-only JSON contract (version 1).  On failure ``out`` is
// left untouched so the caller can keep showing the last valid snapshot.
bool ParseSnapshotJson(const std::string& utf8, Snapshot& out);

}  // namespace aiq
