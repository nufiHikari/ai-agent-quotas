// Offline tests for the DeskBand snapshot parser and presentation rules.
// Does not touch the registry, Explorer, the network or real quota data.

#include "presentation.h"
#include "snapshot.h"

#include <windows.h>

#include <objbase.h>
#include <shobjidl.h>

#include <cstdint>
#include <cwchar>
#include <fstream>
#include <iostream>
#include <string>
#include <vector>

namespace {

int g_checks = 0;
int g_failures = 0;

void Check(bool condition, const char* expression, int line) {
  ++g_checks;
  if (!condition) {
    ++g_failures;
    std::cerr << "FAIL line " << line << ": " << expression << "\n";
  }
}

std::string ToUtf8(const std::wstring& wide) {
  if (wide.empty()) {
    return {};
  }
  const int size = static_cast<int>(wide.size());
  const int needed = WideCharToMultiByte(CP_UTF8, 0, wide.data(), size, nullptr, 0,
                                         nullptr, nullptr);
  if (needed <= 0) {
    return {};
  }
  std::string utf8(static_cast<std::size_t>(needed), '\0');
  WideCharToMultiByte(CP_UTF8, 0, wide.data(), size, utf8.data(), needed, nullptr,
                      nullptr);
  return utf8;
}

void CheckWide(const std::wstring& actual, const std::wstring& expected, int line) {
  ++g_checks;
  if (actual != expected) {
    ++g_failures;
    std::cerr << "FAIL line " << line << ": expected [" << ToUtf8(expected)
              << "] got [" << ToUtf8(actual) << "]\n";
  }
}

void CheckInt(long long actual, long long expected, int line) {
  ++g_checks;
  if (actual != expected) {
    ++g_failures;
    std::cerr << "FAIL line " << line << ": expected " << expected << " got "
              << actual << "\n";
  }
}

#define CHECK(expr) Check((expr), #expr, __LINE__)
#define CHECK_WIDE(actual, expected) CheckWide((actual), (expected), __LINE__)
#define CHECK_INT(actual, expected) CheckInt((actual), (expected), __LINE__)

const char kValidSnapshot[] = R"JSON({
  "version": 1,
  "visible": true,
  "updated_ms": 1700000000000,
  "updated_text": "10:35:21",
  "attempt_ms": 1700000001000,
  "stale": false,
  "stale_after_seconds": 600,
  "lowest_percent": 20,
  "has_errors": true,
  "notice": "",
  "groups": [
    {
      "title": "Antigravity",
      "error": "",
      "details": ["Plan: Pro"],
      "windows": [
        {"label": "5h", "percent": 50, "reset": "2h 10m \u00b7 12:30"},
        {"label": "Weekly", "percent": 20, "reset": "3d 4h \u00b7 01-01 00:00"}
      ]
    },
    {
      "title": "Codex",
      "error": "",
      "details": [],
      "windows": [{"label": "5h", "percent": 45, "reset": "\u2014"}]
    },
    {
      "title": "OpenCode Go",
      "error": "offline \u2026",
      "details": [],
      "windows": []
    }
  ]
})JSON";

aiq::Snapshot MakeSnapshot(int percent, bool error = false) {
  aiq::Snapshot snapshot;
  snapshot.valid = true;
  snapshot.visible = true;
  snapshot.updated_ms = 100000;
  snapshot.updated_text = L"10:35:21";
  snapshot.stale_after_seconds = 600;
  aiq::QuotaGroup group;
  group.title = L"Provider";
  if (error) {
    group.error = L"offline";
  } else {
    aiq::QuotaWindow window;
    window.label = L"5h";
    window.percent = percent;
    window.reset = L"\u2014";
    group.windows.push_back(window);
  }
  snapshot.groups.push_back(group);
  return snapshot;
}

void TestValidSnapshot() {
  aiq::Snapshot snapshot;
  CHECK(aiq::ParseSnapshotJson(kValidSnapshot, snapshot));
  CHECK(snapshot.valid);
  CHECK(snapshot.visible);
  CHECK_INT(snapshot.updated_ms, 1700000000000LL);
  CHECK_WIDE(snapshot.updated_text, L"10:35:21");
  CHECK_INT(snapshot.attempt_ms, 1700000001000LL);
  CHECK(!snapshot.stale);
  CHECK_INT(snapshot.stale_after_seconds, 600);
  CHECK(snapshot.summary_present);
  CHECK_INT(snapshot.lowest_percent, 20);
  CHECK(snapshot.has_errors);
  CHECK(snapshot.notice.empty());
  CHECK_INT(static_cast<long long>(snapshot.groups.size()), 3);
  CHECK_WIDE(snapshot.groups[0].title, L"Antigravity");
  CHECK_INT(static_cast<long long>(snapshot.groups[0].details.size()), 1);
  CHECK_WIDE(snapshot.groups[0].details[0], L"Plan: Pro");
  CHECK_INT(static_cast<long long>(snapshot.groups[0].windows.size()), 2);
  CHECK_WIDE(snapshot.groups[0].windows[0].reset, L"2h 10m \u00b7 12:30");
  CHECK_INT(snapshot.groups[0].windows[1].percent, 20);
  CHECK_WIDE(snapshot.groups[1].windows[0].reset, L"\u2014");
  CHECK_WIDE(snapshot.groups[2].error, L"offline \u2026");

  const aiq::Presentation presentation =
      aiq::BuildPresentation(snapshot, 1700000002000);
  CHECK(!presentation.hidden);
  CHECK_INT(presentation.lowest_percent, 20);
  CHECK(presentation.has_errors);
  CHECK(!presentation.stale);
  CHECK(presentation.severity == aiq::Severity::Warning);
  CHECK_WIDE(presentation.label, L"AI 20%");
  CHECK_WIDE(aiq::FormatUpdated(snapshot), L"10:35:21");
}

void TestUnicodeEscapesAndSanitization() {
  const std::string json = R"JSON({
    "version": 1,
    "visible": true,
    "updated_ms": 5,
    "updated_text": "10:00",
    "notice": "line\nbreak\u202Eevil",
    "groups": [{
      "title": "  Bad\u0007\nTitle\u202E ",
      "error": "  Bearer sk-verysecret123456\n next  ",
      "windows": [],
      "details": []
    }]
  })JSON";
  aiq::Snapshot snapshot;
  CHECK(aiq::ParseSnapshotJson(json, snapshot));
  CHECK_INT(static_cast<long long>(snapshot.groups.size()), 1);
  CHECK_WIDE(snapshot.groups[0].title, L"Bad Title");
  CHECK(snapshot.groups[0].error.find(L"sk-verysecret") == std::wstring::npos);
  CHECK_WIDE(snapshot.notice, L"line break evil");

  const std::string surrogate = R"JSON({
    "version": 1, "visible": true,
    "groups": [{"title": "\u4e2d\u6587 \ud83d\ude00", "windows": []}]
  })JSON";
  aiq::Snapshot unicode_snapshot;
  CHECK(aiq::ParseSnapshotJson(surrogate, unicode_snapshot));
  CHECK_WIDE(unicode_snapshot.groups[0].title, L"\u4e2d\u6587 \U0001F600");

  std::string long_title(300, 'x');
  const std::string truncated = "{\"version\":1,\"visible\":true,\"groups\":[{\"title\":\"" +
                               long_title + "\",\"windows\":[]}]}";
  aiq::Snapshot truncated_snapshot;
  CHECK(aiq::ParseSnapshotJson(truncated, truncated_snapshot));
  CHECK_INT(static_cast<long long>(truncated_snapshot.groups[0].title.size()), 64);
  CHECK(truncated_snapshot.groups[0].title.back() == L'\u2026');

  const std::string invalid_utf8 =
      "{\"version\":1,\"visible\":true,\"groups\":[{\"title\":\"\xff\xfe\",\"windows\":[]}]}";
  aiq::Snapshot invalid_snapshot;
  CHECK(aiq::ParseSnapshotJson(invalid_utf8, invalid_snapshot));
  CHECK_WIDE(invalid_snapshot.groups[0].title, L"Provider");
}

void TestLimitsAndPercentClamp() {
  std::string json = R"JSON({"version":1,"visible":true,"groups":[)JSON";
  for (int g = 0; g < 7; ++g) {
    if (g != 0) {
      json += ",";
    }
    json += "{\"title\":\"G" + std::to_string(g) +
            "\",\"details\":[\"d1\",\"d2\",\"d3\"],\"windows\":[";
    for (int w = 0; w < 6; ++w) {
      if (w != 0) {
        json += ",";
      }
      json += "{\"label\":\"w" + std::to_string(w) +
              "\",\"percent\":" + (w == 0 ? "150" : "50") +
              ",\"reset\":\"\"}";
    }
    json += "]}";
  }
  json += "]}";

  aiq::Snapshot snapshot;
  CHECK(aiq::ParseSnapshotJson(json, snapshot));
  CHECK_INT(static_cast<long long>(snapshot.groups.size()), 5);
  CHECK_INT(static_cast<long long>(snapshot.groups[0].windows.size()), 4);
  CHECK_INT(static_cast<long long>(snapshot.groups[0].details.size()), 2);
  CHECK_INT(snapshot.groups[0].windows[0].percent, 100);
  CHECK_WIDE(snapshot.groups[0].windows[0].reset, L"\u2014");
  CHECK_INT(snapshot.updated_ms, 0);
  CHECK_INT(snapshot.attempt_ms, 0);
  CHECK_INT(snapshot.stale_after_seconds, 900);
  CHECK(!snapshot.stale);
  CHECK(!snapshot.summary_present);
  CHECK_INT(snapshot.lowest_percent, -1);
  CHECK(!snapshot.has_errors);
}

void TestSummaryOverridesTruncatedGroups() {
  std::string json =
      R"JSON({"version":1,"visible":true,"lowest_percent":5,"has_errors":true,"groups":[)JSON";
  for (int g = 0; g < 6; ++g) {
    if (g != 0) {
      json += ",";
    }
    json += "{\"title\":\"G" + std::to_string(g) +
            "\",\"windows\":[{\"label\":\"5h\",\"percent\":" +
            std::to_string(g == 5 ? 5 : 60) + ",\"reset\":\"\"}]}";
  }
  json += "]}";

  aiq::Snapshot snapshot;
  CHECK(aiq::ParseSnapshotJson(json, snapshot));
  CHECK_INT(static_cast<long long>(snapshot.groups.size()), 5);
  CHECK(snapshot.summary_present);
  CHECK_INT(snapshot.lowest_percent, 5);
  CHECK(snapshot.has_errors);
  const aiq::Presentation presentation =
      aiq::BuildPresentation(snapshot, snapshot.updated_ms);
  CHECK_INT(presentation.lowest_percent, 5);
  CHECK(presentation.has_errors);
  CHECK(presentation.severity == aiq::Severity::Critical);
  CHECK_WIDE(presentation.label, L"AI 5%");

  // Top-level error flag must also win when all parsed windows look healthy.
  const std::string error_summary = R"JSON({
    "version": 1, "visible": true, "lowest_percent": 80, "has_errors": true,
    "groups": [{"title": "A", "windows": [{"label": "5h", "percent": 80}]}]
  })JSON";
  aiq::Snapshot error_snapshot;
  CHECK(aiq::ParseSnapshotJson(error_summary, error_snapshot));
  const aiq::Presentation error_presentation =
      aiq::BuildPresentation(error_snapshot, 0);
  CHECK(error_presentation.has_errors);
  CHECK(error_presentation.severity == aiq::Severity::Warning);
  CHECK_WIDE(error_presentation.label, L"AI 80%");

  const std::string null_lowest = R"JSON({
    "version": 1, "visible": true, "lowest_percent": null, "has_errors": false,
    "groups": [{"title": "A", "windows": []}]
  })JSON";
  aiq::Snapshot empty_snapshot;
  CHECK(aiq::ParseSnapshotJson(null_lowest, empty_snapshot));
  CHECK(empty_snapshot.summary_present);
  CHECK_INT(empty_snapshot.lowest_percent, -1);
  CHECK_WIDE(aiq::BuildPresentation(empty_snapshot, 0).label, L"AI \u2026");

  aiq::Snapshot preserved;
  preserved.updated_text = L"keep";
  CHECK(!aiq::ParseSnapshotJson(
      R"JSON({"version":1,"visible":true,"lowest_percent":"bad"})JSON",
      preserved));
  CHECK(!aiq::ParseSnapshotJson(
      R"JSON({"version":1,"visible":true,"lowest_percent":5,"has_errors":1})JSON",
      preserved));
  CHECK_WIDE(preserved.updated_text, L"keep");
}

void TestMalformedJsonIsRejected() {
  const char* bad_inputs[] = {
      "",
      "null",
      "[]",
      "{}",
      "{\"version\":2,\"visible\":true}",
      "{\"version\":1}",
      "{\"version\":1,\"visible\":1}",
      "{\"version\":1,\"visible\":true,\"groups\":{}}",
      "{\"version\":1,\"visible\":true,\"groups\":[{\"title\":1}]}",
      "{\"version\":1,\"visible\":true,\"groups\":[{\"title\":\"a\",\"windows\":[{\"label\":\"5h\",\"percent\":-1}]}]}",
      "{\"version\":1,\"visible\":true,\"groups\":[{\"title\":\"a\",\"windows\":[{\"label\":\"5h\",\"percent\":1.5}]}]}",
      "{\"version\":1,\"visible\":true,\"version\":1}",
      "{\"version\":1,\"visible\":true,}",
      "{\"version\":1,\"visible\":true} trailing",
      "{\"version\":1,\"visible\":true,\"notice\":\"\\uD800\"}",
      "{{{{{{{{{{{{{{{{{{{{{{{{{{{{{{{{",
  };
  for (const char* input : bad_inputs) {
    aiq::Snapshot preserved;
    preserved.valid = true;
    preserved.visible = true;
    preserved.updated_text = L"keep";
    CHECK(!aiq::ParseSnapshotJson(input, preserved));
    CHECK(preserved.valid);
    CHECK(preserved.visible);
    CHECK_WIDE(preserved.updated_text, L"keep");
  }
}

void TestThresholds() {
  struct Case {
    int percent;
    aiq::Severity severity;
  };
  const Case cases[] = {
      {100, aiq::Severity::Normal},   {25, aiq::Severity::Normal},
      {24, aiq::Severity::Warning},   {10, aiq::Severity::Warning},
      {9, aiq::Severity::Critical},   {0, aiq::Severity::Critical},
  };
  for (const Case& test : cases) {
    const aiq::Snapshot snapshot = MakeSnapshot(test.percent);
    const aiq::Presentation presentation =
        aiq::BuildPresentation(snapshot, snapshot.updated_ms + 1000);
    CHECK(presentation.severity == test.severity);
    CHECK_INT(presentation.lowest_percent, test.percent);
    CHECK_WIDE(presentation.label,
               L"AI " + std::to_wstring(test.percent) + L"%");
  }

  const aiq::Snapshot with_error = MakeSnapshot(80, true);
  const aiq::Presentation error_presentation =
      aiq::BuildPresentation(with_error, with_error.updated_ms + 1000);
  CHECK(error_presentation.has_errors);
  CHECK(error_presentation.severity == aiq::Severity::Warning);
  CHECK_WIDE(error_presentation.label, L"AI \u2026");
}

void TestMinimumAcrossGroupsAndErrors() {
  aiq::Snapshot snapshot;
  snapshot.valid = true;
  snapshot.visible = true;
  snapshot.updated_ms = 5000;
  snapshot.stale_after_seconds = 60;

  aiq::QuotaGroup healthy;
  healthy.title = L"A";
  healthy.windows.push_back({L"5h", 60, L"\u2014"});
  healthy.windows.push_back({L"Weekly", 30, L"\u2014"});
  snapshot.groups.push_back(healthy);

  aiq::QuotaGroup failed;
  failed.title = L"B";
  failed.error = L"offline";
  failed.windows.push_back({L"stale-window", 1, L"\u2014"});
  snapshot.groups.push_back(failed);

  aiq::QuotaGroup lower;
  lower.title = L"C";
  lower.windows.push_back({L"5h", 25, L"\u2014"});
  snapshot.groups.push_back(lower);

  const aiq::Presentation presentation = aiq::BuildPresentation(snapshot, 6000);
  CHECK_INT(presentation.lowest_percent, 25);
  CHECK(presentation.has_errors);
  CHECK(presentation.severity == aiq::Severity::Warning);
  CHECK_WIDE(presentation.label, L"AI 25%");
  CHECK_INT(aiq::GroupLowestPercent(failed), -1);
  CHECK_INT(aiq::GroupLowestPercent(healthy), 30);
}

void TestHiddenAndStaleStates() {
  aiq::Snapshot snapshot = MakeSnapshot(45);
  snapshot.stale_after_seconds = 10;
  snapshot.updated_ms = 1000;

  aiq::Presentation fresh = aiq::BuildPresentation(snapshot, 10999);
  CHECK(!fresh.stale);
  CHECK(fresh.severity == aiq::Severity::Normal);
  CHECK_WIDE(fresh.label, L"AI 45%");

  aiq::Presentation timed_out = aiq::BuildPresentation(snapshot, 11001);
  CHECK(timed_out.stale);
  CHECK(timed_out.severity == aiq::Severity::Warning);
  CHECK_WIDE(timed_out.label, L"AI 45% !");

  aiq::Presentation forced = aiq::BuildPresentation(snapshot, 2000, true);
  CHECK(forced.stale);
  CHECK_WIDE(forced.label, L"AI 45% !");

  aiq::Snapshot explicit_stale = MakeSnapshot(5);
  explicit_stale.stale = true;
  const aiq::Presentation critical_stale =
      aiq::BuildPresentation(explicit_stale, explicit_stale.updated_ms);
  CHECK(critical_stale.stale);
  CHECK(critical_stale.severity == aiq::Severity::Critical);
  CHECK_WIDE(critical_stale.label, L"AI 5% !");

  aiq::Snapshot hidden = MakeSnapshot(45);
  hidden.visible = false;
  const aiq::Presentation hidden_presentation =
      aiq::BuildPresentation(hidden, hidden.updated_ms);
  CHECK(hidden_presentation.hidden);
  CHECK(hidden_presentation.label.empty());
  CHECK(hidden_presentation.severity == aiq::Severity::Unknown);

  aiq::Snapshot empty;
  empty.valid = true;
  empty.visible = true;
  const aiq::Presentation loading = aiq::BuildPresentation(empty, 0);
  CHECK(!loading.hidden);
  CHECK(!loading.stale);
  CHECK(loading.severity == aiq::Severity::Unknown);
  CHECK_WIDE(loading.label, L"AI \u2026");
  CHECK_WIDE(aiq::FormatUpdated(empty), L"never");

  aiq::Snapshot no_updated_but_stale = empty;
  no_updated_but_stale.stale = true;
  const aiq::Presentation failed = aiq::BuildPresentation(no_updated_but_stale, 0);
  CHECK(failed.severity == aiq::Severity::Warning);
  CHECK_WIDE(failed.label, L"AI \u2026 !");
}

const char* SeverityName(aiq::Severity severity) {
  switch (severity) {
    case aiq::Severity::Normal:
      return "normal";
    case aiq::Severity::Warning:
      return "warning";
    case aiq::Severity::Critical:
      return "critical";
    case aiq::Severity::Unknown:
    default:
      return "unknown";
  }
}

// Loads the built DLL in-process (no registration) and exercises the COM
// exports, QueryInterface matrix, GetBandInfo and unload accounting.
//   DeskBandTests.exe --com <AiQuotasDeskBand.dll>
using DllGetClassObjectFn = HRESULT(STDAPICALLTYPE*)(REFCLSID, REFIID, LPVOID*);
using DllCanUnloadNowFn = HRESULT(STDAPICALLTYPE*)();

int TestComServer(const char* narrow_path) {
  const int start_checks = g_checks;
  const int start_failures = g_failures;
  const int length = MultiByteToWideChar(CP_UTF8, 0, narrow_path, -1, nullptr, 0);
  if (length <= 0) {
    std::cerr << "com: invalid UTF-8 path\n";
    return 1;
  }
  std::vector<wchar_t> buffer(static_cast<std::size_t>(length));
  MultiByteToWideChar(CP_UTF8, 0, narrow_path, -1, buffer.data(), length);
  HMODULE module = LoadLibraryW(buffer.data());
  if (module == nullptr) {
    std::cerr << "com: LoadLibrary failed: " << GetLastError() << "\n";
    return 1;
  }

#pragma warning(push)
#pragma warning(disable : 4191)
  auto get_class_object = reinterpret_cast<DllGetClassObjectFn>(
      reinterpret_cast<void*>(GetProcAddress(module, "DllGetClassObject")));
  auto can_unload_now = reinterpret_cast<DllCanUnloadNowFn>(
      reinterpret_cast<void*>(GetProcAddress(module, "DllCanUnloadNow")));
#pragma warning(pop)
  CHECK(get_class_object != nullptr);
  CHECK(can_unload_now != nullptr);
  if (get_class_object == nullptr || can_unload_now == nullptr) {
    FreeLibrary(module);
    return 1;
  }

  const GUID clsid = {0x6f2b8c1e,
                      0x4a7d,
                      0x4e93,
                      {0x9c, 0x5b, 0x1d, 0x8e, 0x7a, 0x3f, 0x2b, 0x64}};
  const GUID unknown_clsid = {0x11111111,
                              0x2222,
                              0x3333,
                              {0x44, 0x44, 0x55, 0x55, 0x66, 0x66, 0x77, 0x77}};

  IClassFactory* factory = nullptr;
  CHECK(get_class_object(unknown_clsid, IID_IClassFactory,
                         reinterpret_cast<LPVOID*>(&factory)) ==
        CLASS_E_CLASSNOTAVAILABLE);
  CHECK(factory == nullptr);
  HRESULT hr = get_class_object(clsid, IID_IClassFactory,
                                reinterpret_cast<LPVOID*>(&factory));
  CHECK(hr == S_OK);
  CHECK(factory != nullptr);
  if (factory == nullptr) {
    FreeLibrary(module);
    return 1;
  }
  CHECK(can_unload_now() == S_FALSE);

  IUnknown* unknown = nullptr;
  hr = factory->CreateInstance(nullptr, IID_IUnknown,
                               reinterpret_cast<void**>(&unknown));
  CHECK(hr == S_OK);
  CHECK(unknown != nullptr);
  if (unknown == nullptr) {
    factory->Release();
    FreeLibrary(module);
    return 1;
  }

  IDeskBand2* deskband2 = nullptr;
  IDeskBand* deskband = nullptr;
  IDockingWindow* docking = nullptr;
  IOleWindow* ole_window = nullptr;
  IObjectWithSite* site = nullptr;
  IPersistStream* persist_stream = nullptr;
  IPersist* persist = nullptr;
  IClassFactory* not_factory = nullptr;
  CHECK(unknown->QueryInterface(IID_IDeskBand2,
                                reinterpret_cast<void**>(&deskband2)) == S_OK);
  CHECK(unknown->QueryInterface(IID_IDeskBand,
                                reinterpret_cast<void**>(&deskband)) == S_OK);
  CHECK(unknown->QueryInterface(IID_IDockingWindow,
                                reinterpret_cast<void**>(&docking)) == S_OK);
  CHECK(unknown->QueryInterface(IID_IOleWindow,
                                reinterpret_cast<void**>(&ole_window)) == S_OK);
  CHECK(unknown->QueryInterface(IID_IObjectWithSite,
                                reinterpret_cast<void**>(&site)) == S_OK);
  CHECK(unknown->QueryInterface(IID_IPersistStream,
                                reinterpret_cast<void**>(&persist_stream)) == S_OK);
  CHECK(unknown->QueryInterface(IID_IPersist,
                                reinterpret_cast<void**>(&persist)) == S_OK);
  CHECK(unknown->QueryInterface(IID_IClassFactory,
                                reinterpret_cast<void**>(&not_factory)) ==
        E_NOINTERFACE);
  CHECK(not_factory == nullptr);

  if (persist_stream != nullptr) {
    CLSID class_id{};
    CHECK(persist_stream->GetClassID(&class_id) == S_OK);
    CHECK(InlineIsEqualGUID(class_id, clsid) != FALSE);
    CHECK(persist_stream->IsDirty() == S_FALSE);
  }
  if (deskband2 != nullptr) {
    DESKBANDINFO info{};
    const DWORD requested = DBIM_MINSIZE | DBIM_MAXSIZE | DBIM_INTEGRAL |
                            DBIM_ACTUAL | DBIM_TITLE | DBIM_MODEFLAGS |
                            DBIM_BKCOLOR;
    info.dwMask = requested;
    CHECK(deskband2->GetBandInfo(0, 0, &info) == S_OK);
    CHECK(info.dwMask == requested);
    CHECK(info.ptActual.x == 0);
    CHECK(info.ptActual.y > 0);
    CHECK(info.ptMinSize.x == 0);
    CHECK(info.dwModeFlags == DBIF_VIEWMODE_NORMAL);
    CHECK(std::wcscmp(info.wszTitle, L"AI Quotas") == 0);
    BOOL can_render = FALSE;
    CHECK(deskband2->CanRenderComposited(&can_render) == S_OK);
    CHECK(can_render != FALSE);
    BOOL composition = FALSE;
    CHECK(deskband2->GetCompositionState(&composition) == S_OK);
    CHECK(composition != FALSE);
    CHECK(deskband2->ShowDW(TRUE) == S_OK);
    CHECK(deskband2->CloseDW(0) == S_OK);
  }
  if (ole_window != nullptr) {
    HWND window = reinterpret_cast<HWND>(1);
    CHECK(ole_window->GetWindow(&window) == E_FAIL);
    CHECK(window == nullptr);
  }
  if (site != nullptr) {
    IUnknown* got_site = nullptr;
    CHECK(site->GetSite(IID_IUnknown, reinterpret_cast<void**>(&got_site)) ==
          E_FAIL);
    CHECK(got_site == nullptr);
    CHECK(site->SetSite(nullptr) == S_OK);
  }

  if (not_factory != nullptr) {
    not_factory->Release();
  }
  if (persist != nullptr) {
    persist->Release();
  }
  if (persist_stream != nullptr) {
    persist_stream->Release();
  }
  if (site != nullptr) {
    site->Release();
  }
  if (ole_window != nullptr) {
    ole_window->Release();
  }
  if (docking != nullptr) {
    docking->Release();
  }
  if (deskband != nullptr) {
    deskband->Release();
  }
  if (deskband2 != nullptr) {
    deskband2->Release();
  }
  unknown->Release();

  CHECK(can_unload_now() == S_FALSE);
  factory->Release();
  CHECK(can_unload_now() == S_OK);
  FreeLibrary(module);

  const int checks = g_checks - start_checks;
  const int failures = g_failures - start_failures;
  if (failures != 0) {
    std::cerr << "ComServerTests: " << failures << " of " << checks
              << " checks failed.\n";
    return 1;
  }
  std::cout << "ComServerTests: all " << checks << " checks passed.\n";
  return 0;
}

// Optional cross-language contract probe used during manual verification:
//   DeskBandTests.exe --probe <snapshot.json>
int Probe(const char* path) {
  std::ifstream stream(path, std::ios::binary);
  if (!stream) {
    std::cerr << "probe: cannot open file\n";
    return 1;
  }
  std::string data((std::istreambuf_iterator<char>(stream)),
                   std::istreambuf_iterator<char>());
  if (data.size() > aiq::kMaxSnapshotBytes) {
    std::cerr << "probe: file too large\n";
    return 1;
  }
  aiq::Snapshot snapshot;
  if (!aiq::ParseSnapshotJson(data, snapshot)) {
    std::cerr << "probe: parse failed\n";
    return 1;
  }
  const aiq::Presentation presentation =
      aiq::BuildPresentation(snapshot, snapshot.updated_ms);
  std::size_t windows = 0;
  for (const aiq::QuotaGroup& group : snapshot.groups) {
    windows += group.windows.size();
  }
  std::cout << "OK hidden=" << (presentation.hidden ? 1 : 0)
            << " severity=" << SeverityName(presentation.severity)
            << " lowest=" << presentation.lowest_percent
            << " stale=" << (presentation.stale ? 1 : 0)
            << " groups=" << snapshot.groups.size() << " windows=" << windows
            << " label=" << ToUtf8(presentation.label) << "\n";
  return 0;
}

}  // namespace

int main(int argc, char** argv) {
  if (argc == 3 && std::string(argv[1]) == "--probe") {
    return Probe(argv[2]);
  }
  if (argc == 3 && std::string(argv[1]) == "--com") {
    return TestComServer(argv[2]);
  }
  if (argc != 1) {
    std::cerr << "usage: DeskBandTests.exe [--probe snapshot.json] [--com dll]\n";
    return 2;
  }

  TestValidSnapshot();
  TestUnicodeEscapesAndSanitization();
  TestLimitsAndPercentClamp();
  TestMalformedJsonIsRejected();
  TestThresholds();
  TestMinimumAcrossGroupsAndErrors();
  TestSummaryOverridesTruncatedGroups();
  TestHiddenAndStaleStates();

  if (g_failures != 0) {
    std::cerr << "DeskBandTests: " << g_failures << " of " << g_checks
              << " checks failed.\n";
    return 1;
  }
  std::cout << "DeskBandTests: all " << g_checks << " checks passed.\n";
  return 0;
}
