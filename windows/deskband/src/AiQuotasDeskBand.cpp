// Native Windows 10 DeskBand for AI Agent Quotas.
//
// Runs inside Explorer.  It only reads a bounded local JSON snapshot from
// %LOCALAPPDATA%\ai-agent-quotas\ and signals a named event when the user asks
// for a refresh.  It never runs Python, touches the network, reads
// credentials or launches processes.

#include <windows.h>
#include <windowsx.h>

#include <commctrl.h>
#include <shobjidl.h>
#include <strsafe.h>

#include <algorithm>
#include <cstdint>
#include <new>
#include <string>
#include <utility>
#include <vector>

#include "presentation.h"
#include "snapshot.h"

namespace {

const GUID kClsid = {0x6f2b8c1e,
                     0x4a7d,
                     0x4e93,
                     {0x9c, 0x5b, 0x1d, 0x8e, 0x7a, 0x3f, 0x2b, 0x64}};

constexpr wchar_t kBandWindowClass[] = L"AiQuotasDeskBandWindow";
constexpr wchar_t kPopupWindowClass[] = L"AiQuotasDeskBandPopup";
constexpr wchar_t kRefreshEventName[] = L"Local\\AiAgentQuotas.RefreshEvent";
constexpr wchar_t kSnapshotFileName[] = L"taskbar-snapshot.json";

constexpr UINT_PTR kTimerId = 1;
constexpr UINT kTimerIntervalMs = 500;
constexpr UINT kMsgHidePopup = WM_APP + 1;
constexpr ULONGLONG kPopupReopenGuardMs = 250;
constexpr ULONGLONG kRefreshTimeoutMs = 60000;
constexpr ULONGLONG kSnapshotRecheckMs = 10000;
constexpr ULONGLONG kSnapshotRetryMs = 1000;

constexpr int kBandHeightDip = 24;
constexpr int kBandPadDip = 10;
constexpr int kBandDotDip = 8;
constexpr int kBandGapDip = 6;
constexpr int kBandMinWidthDip = 56;
constexpr int kPopupWidthDip = 420;
constexpr int kPopupPadDip = 14;
constexpr int kPopupHeaderDip = 26;
constexpr int kPopupRowDip = 18;
constexpr int kPopupButtonWidthDip = 112;
constexpr int kPopupButtonHeightDip = 26;

HINSTANCE g_instance = nullptr;
volatile LONG g_liveObjects = 0;
volatile LONG g_serverLocks = 0;
bool g_classesRegistered = false;

int Scale(int dip, int dpi) { return MulDiv(dip, dpi, 96); }

struct Palette {
  COLORREF bg;
  COLORREF text;
  COLORREF muted;
  COLORREF border;
  COLORREF normal;
  COLORREF warning;
  COLORREF critical;
  COLORREF unknown;
  COLORREF button;
  COLORREF button_hover;
  COLORREF button_border;
};

bool SamePalette(const Palette& a, const Palette& b) {
  return a.bg == b.bg && a.text == b.text && a.muted == b.muted &&
         a.border == b.border && a.normal == b.normal && a.warning == b.warning &&
         a.critical == b.critical && a.unknown == b.unknown && a.button == b.button &&
         a.button_hover == b.button_hover && a.button_border == b.button_border;
}

// Read the same per-user theme flag the taskbar follows.  This is a local
// static setting; no system modification and no network access.
bool IsLightTaskbarTheme() {
  DWORD value = 0;
  DWORD size = sizeof(value);
  const LSTATUS status = RegGetValueW(
      HKEY_CURRENT_USER,
      L"Software\\Microsoft\\Windows\\CurrentVersion\\Themes\\Personalize",
      L"SystemUsesLightTheme", RRF_RT_REG_DWORD, nullptr, &value, &size);
  return status == ERROR_SUCCESS && value != 0;
}

bool IsHighContrastEnabled() {
  HIGHCONTRASTW info{};
  info.cbSize = sizeof(info);
  if (!SystemParametersInfoW(SPI_GETHIGHCONTRAST, sizeof(info), &info, 0)) {
    return false;
  }
  return (info.dwFlags & HCF_HIGHCONTRASTON) != 0;
}

Palette CurrentPalette() {
  if (IsHighContrastEnabled()) {
    const COLORREF background = GetSysColor(COLOR_WINDOW);
    const COLORREF text = GetSysColor(COLOR_WINDOWTEXT);
    return {background,
            text,
            GetSysColor(COLOR_GRAYTEXT),
            text,
            RGB(0, 140, 70),
            RGB(180, 110, 0),
            RGB(200, 40, 40),
            GetSysColor(COLOR_GRAYTEXT),
            GetSysColor(COLOR_BTNFACE),
            GetSysColor(COLOR_HIGHLIGHT),
            text};
  }
  if (IsLightTaskbarTheme()) {
    return {RGB(250, 250, 250),
            RGB(26, 26, 26),
            RGB(85, 85, 85),
            RGB(200, 200, 200),
            RGB(22, 128, 61),
            RGB(166, 98, 0),
            RGB(191, 38, 38),
            RGB(100, 100, 100),
            RGB(238, 238, 238),
            RGB(224, 224, 224),
            RGB(160, 160, 160)};
  }
  return {RGB(32, 32, 32),
          RGB(245, 245, 245),
          RGB(180, 180, 180),
          RGB(90, 90, 90),
          RGB(76, 217, 100),
          RGB(255, 214, 10),
          RGB(255, 69, 58),
          RGB(142, 142, 147),
          RGB(48, 48, 48),
          RGB(64, 64, 64),
          RGB(110, 110, 110)};
}

COLORREF SeverityColor(const Palette& palette, aiq::Severity severity) {
  switch (severity) {
    case aiq::Severity::Normal:
      return palette.normal;
    case aiq::Severity::Warning:
      return palette.warning;
    case aiq::Severity::Critical:
      return palette.critical;
    case aiq::Severity::Unknown:
    default:
      return palette.unknown;
  }
}

aiq::Severity PercentSeverity(int percent) {
  if (percent < 0) {
    return aiq::Severity::Unknown;
  }
  if (percent < 10) {
    return aiq::Severity::Critical;
  }
  if (percent < 25) {
    return aiq::Severity::Warning;
  }
  return aiq::Severity::Normal;
}

HFONT CreateUiFont(int dpi, int point_size, int weight) {
  return CreateFontW(-MulDiv(point_size, dpi, 72), 0, 0, 0, weight, FALSE, FALSE,
                     FALSE, DEFAULT_CHARSET, OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS,
                     CLEARTYPE_QUALITY, DEFAULT_PITCH | FF_DONTCARE, L"Segoe UI");
}

std::int64_t NowEpochMs() {
  FILETIME file_time{};
  GetSystemTimeAsFileTime(&file_time);
  ULARGE_INTEGER value{};
  value.LowPart = file_time.dwLowDateTime;
  value.HighPart = file_time.dwHighDateTime;
  constexpr unsigned long long kUnixEpochDelta100ns = 116444736000000000ULL;
  if (value.QuadPart < kUnixEpochDelta100ns) {
    return 0;
  }
  return static_cast<std::int64_t>((value.QuadPart - kUnixEpochDelta100ns) / 10000ULL);
}

void AppendPathComponent(std::wstring& path, const wchar_t* component) {
  if (!path.empty() && path.back() != L'\\' && path.back() != L'/') {
    path.push_back(L'\\');
  }
  path += component;
}

std::wstring GetSnapshotPath() {
  wchar_t buffer[1024] = {};
  constexpr DWORD kBufferSize = static_cast<DWORD>(ARRAYSIZE(buffer));
  DWORD length = GetEnvironmentVariableW(L"AI_AGENT_QUOTAS_WIN_DIR", buffer,
                                         kBufferSize);
  if (length > 0 && length < kBufferSize) {
    std::wstring path(buffer, length);
    AppendPathComponent(path, kSnapshotFileName);
    return path;
  }

  length = GetEnvironmentVariableW(L"LOCALAPPDATA", buffer, kBufferSize);
  if (length > 0 && length < kBufferSize) {
    std::wstring path(buffer, length);
    AppendPathComponent(path, L"ai-agent-quotas");
    AppendPathComponent(path, kSnapshotFileName);
    return path;
  }

  length = GetEnvironmentVariableW(L"USERPROFILE", buffer, kBufferSize);
  if (length > 0 && length < kBufferSize) {
    std::wstring path(buffer, length);
    AppendPathComponent(path, L"AppData");
    AppendPathComponent(path, L"Local");
    AppendPathComponent(path, L"ai-agent-quotas");
    AppendPathComponent(path, kSnapshotFileName);
    return path;
  }
  return {};
}

class QuotaDeskBand;
LRESULT CALLBACK BandWndProc(HWND hwnd, UINT msg, WPARAM wparam, LPARAM lparam);
LRESULT CALLBACK PopupWndProc(HWND hwnd, UINT msg, WPARAM wparam, LPARAM lparam);
bool EnsureWindowClasses(HINSTANCE instance);

class QuotaDeskBand final : public IDeskBand2,
                            public IObjectWithSite,
                            public IPersistStream {
 public:
  QuotaDeskBand();
  ~QuotaDeskBand();

  // IUnknown
  STDMETHODIMP QueryInterface(REFIID riid, void** ppv) override;
  STDMETHODIMP_(ULONG) AddRef() override;
  STDMETHODIMP_(ULONG) Release() override;

  // IOleWindow
  STDMETHODIMP GetWindow(HWND* phwnd) override;
  STDMETHODIMP ContextSensitiveHelp(BOOL fEnterMode) override;

  // IDockingWindow
  STDMETHODIMP ShowDW(BOOL fShow) override;
  STDMETHODIMP CloseDW(DWORD dwReserved) override;
  STDMETHODIMP ResizeBorderDW(LPCRECT prcBorder, IUnknown* punkToolbarSite,
                              BOOL fReserved) override;

  // IDeskBand / IDeskBand2
  STDMETHODIMP GetBandInfo(DWORD dwBandID, DWORD dwViewMode,
                           DESKBANDINFO* pdbi) override;
  STDMETHODIMP CanRenderComposited(BOOL* pfCanRenderComposited) override;
  STDMETHODIMP SetCompositionState(BOOL fCompositionEnabled) override;
  STDMETHODIMP GetCompositionState(BOOL* pfCompositionEnabled) override;

  // IObjectWithSite
  STDMETHODIMP SetSite(IUnknown* pUnkSite) override;
  STDMETHODIMP GetSite(REFIID riid, void** ppvSite) override;

  // IPersistStream
  STDMETHODIMP GetClassID(CLSID* pClsid) override;
  STDMETHODIMP IsDirty() override;
  STDMETHODIMP Load(IStream* pStm) override;
  STDMETHODIMP Save(IStream* pStm, BOOL fClearDirty) override;
  STDMETHODIMP GetSizeMax(ULARGE_INTEGER* pcbSize) override;

 private:
  friend LRESULT CALLBACK BandWndProc(HWND hwnd, UINT msg, WPARAM wparam,
                                      LPARAM lparam);
  friend LRESULT CALLBACK PopupWndProc(HWND hwnd, UINT msg, WPARAM wparam,
                                       LPARAM lparam);

  int Dpi() const;
  void RefreshTheme();
  void ComputeBandSize();
  int MeasureBandWidth(const std::wstring& label, int dpi) const;
  void ApplyBandLayout();
  void UpdateRebarBand(int width, int height);
  void RefreshPresentation(bool snapshot_changed);
  bool LoadSnapshotFromDisk(bool force);
  void OnTimer();

  void PaintBand(HDC target, const RECT& client);
  void PaintPopup(HDC target, const RECT& client);
  void OnBandClick();
  void ShowPopup();
  void HidePopup();
  void ResizePopupIfVisible();
  void ComputePopupGeometry(int& x, int& y, int& width, int& height) const;
  int CountPopupRows() const;
  int PopupDesiredHeight(int max_height) const;
  RECT PopupButtonRect(int width, int height) const;
  void HandleRefreshClick();
  bool RefreshPendingState();
  bool RequestRefreshEvent() const;
  void CloseDwInternal();

  LRESULT OnBandMessage(HWND hwnd, UINT msg, WPARAM wparam, LPARAM lparam);
  LRESULT OnPopupMessage(HWND hwnd, UINT msg, WPARAM wparam, LPARAM lparam);

  LONG ref_count_ = 1;
  IUnknown* site_ = nullptr;
  HWND hwnd_ = nullptr;
  HWND popup_ = nullptr;
  bool show_dw_ = true;

  std::wstring snapshot_path_;
  aiq::Snapshot snapshot_;
  aiq::Presentation presentation_;
  bool force_stale_ = false;
  bool have_file_stamp_ = false;
  FILETIME file_mtime_{};
  DWORD file_size_ = 0;
  ULONGLONG last_read_tick_ = 0;
  ULONGLONG timer_ticks_ = 0;

  Palette palette_{};
  int band_width_ = 0;
  int band_height_ = kBandHeightDip;

  bool popup_hover_refresh_ = false;
  std::wstring popup_notice_;
  std::int64_t refresh_requested_attempt_ms_ = -1;
  ULONGLONG refresh_requested_tick_ = 0;
  ULONGLONG popup_hidden_tick_ = 0;
};

QuotaDeskBand::QuotaDeskBand() {
  palette_ = CurrentPalette();
  InterlockedIncrement(&g_liveObjects);
}

QuotaDeskBand::~QuotaDeskBand() {
  CloseDwInternal();
  InterlockedDecrement(&g_liveObjects);
}

STDMETHODIMP QuotaDeskBand::QueryInterface(REFIID riid, void** ppv) {
  if (ppv == nullptr) {
    return E_POINTER;
  }
  if (riid == IID_IUnknown || riid == IID_IDeskBand2 || riid == IID_IDeskBand ||
      riid == IID_IDockingWindow || riid == IID_IOleWindow) {
    *ppv = static_cast<IDeskBand2*>(this);
  } else if (riid == IID_IObjectWithSite) {
    *ppv = static_cast<IObjectWithSite*>(this);
  } else if (riid == IID_IPersistStream || riid == IID_IPersist) {
    *ppv = static_cast<IPersistStream*>(this);
  } else {
    *ppv = nullptr;
    return E_NOINTERFACE;
  }
  AddRef();
  return S_OK;
}

STDMETHODIMP_(ULONG) QuotaDeskBand::AddRef() {
  return static_cast<ULONG>(InterlockedIncrement(&ref_count_));
}

STDMETHODIMP_(ULONG) QuotaDeskBand::Release() {
  const LONG remaining = InterlockedDecrement(&ref_count_);
  if (remaining == 0) {
    delete this;
  }
  return static_cast<ULONG>(remaining);
}

STDMETHODIMP QuotaDeskBand::GetWindow(HWND* phwnd) {
  if (phwnd == nullptr) {
    return E_POINTER;
  }
  *phwnd = hwnd_;
  return hwnd_ != nullptr ? S_OK : E_FAIL;
}

STDMETHODIMP QuotaDeskBand::ContextSensitiveHelp(BOOL) {
  return E_NOTIMPL;
}

STDMETHODIMP QuotaDeskBand::ShowDW(BOOL fShow) {
  try {
    show_dw_ = fShow != FALSE;
    if (!show_dw_) {
      HidePopup();
    }
    if (hwnd_ != nullptr) {
      ApplyBandLayout();
    }
    return S_OK;
  } catch (...) {
    return E_FAIL;
  }
}

STDMETHODIMP QuotaDeskBand::CloseDW(DWORD) {
  CloseDwInternal();
  return S_OK;
}

STDMETHODIMP QuotaDeskBand::ResizeBorderDW(LPCRECT, IUnknown*, BOOL) {
  return E_NOTIMPL;
}

STDMETHODIMP QuotaDeskBand::GetBandInfo(DWORD, DWORD, DESKBANDINFO* pdbi) {
  if (pdbi == nullptr) {
    return E_POINTER;
  }
  const DWORD supported = DBIM_MINSIZE | DBIM_MAXSIZE | DBIM_INTEGRAL |
                          DBIM_ACTUAL | DBIM_TITLE | DBIM_MODEFLAGS | DBIM_BKCOLOR;
  const DWORD fill = pdbi->dwMask & supported;
  const int width = presentation_.hidden ? 0 : band_width_;
  const int height = band_height_ > 0 ? band_height_ : kBandHeightDip;

  if ((fill & DBIM_MINSIZE) != 0) {
    pdbi->ptMinSize.x = width;
    pdbi->ptMinSize.y = height;
  }
  if ((fill & DBIM_MAXSIZE) != 0) {
    pdbi->ptMaxSize.x = width;
    pdbi->ptMaxSize.y = height;
  }
  if ((fill & DBIM_INTEGRAL) != 0) {
    pdbi->ptIntegral.x = 1;
    pdbi->ptIntegral.y = 1;
  }
  if ((fill & DBIM_ACTUAL) != 0) {
    pdbi->ptActual.x = width;
    pdbi->ptActual.y = height;
  }
  if ((fill & DBIM_TITLE) != 0) {
    StringCchCopyW(pdbi->wszTitle, ARRAYSIZE(pdbi->wszTitle), L"AI Quotas");
  }
  if ((fill & DBIM_MODEFLAGS) != 0) {
    pdbi->dwModeFlags = DBIF_VIEWMODE_NORMAL;
  }
  if ((fill & DBIM_BKCOLOR) != 0) {
    pdbi->crBkgnd = 0;
  }
  pdbi->dwMask = fill;
  return S_OK;
}

STDMETHODIMP QuotaDeskBand::CanRenderComposited(BOOL* pfCanRenderComposited) {
  if (pfCanRenderComposited == nullptr) {
    return E_POINTER;
  }
  *pfCanRenderComposited = TRUE;
  return S_OK;
}

STDMETHODIMP QuotaDeskBand::SetCompositionState(BOOL) { return S_OK; }

STDMETHODIMP QuotaDeskBand::GetCompositionState(BOOL* pfCompositionEnabled) {
  if (pfCompositionEnabled == nullptr) {
    return E_POINTER;
  }
  *pfCompositionEnabled = TRUE;
  return S_OK;
}

STDMETHODIMP QuotaDeskBand::SetSite(IUnknown* pUnkSite) {
  try {
    if (pUnkSite == site_) {
      return S_OK;
    }
    CloseDwInternal();
    if (site_ != nullptr) {
      site_->Release();
      site_ = nullptr;
    }
    if (pUnkSite == nullptr) {
      return S_OK;
    }
    site_ = pUnkSite;
    site_->AddRef();

    IOleWindow* ole_window = nullptr;
    HRESULT hr = site_->QueryInterface(
        IID_IOleWindow, reinterpret_cast<void**>(&ole_window));
    if (FAILED(hr) || ole_window == nullptr) {
      return FAILED(hr) ? hr : E_FAIL;
    }
    HWND parent = nullptr;
    hr = ole_window->GetWindow(&parent);
    ole_window->Release();
    if (FAILED(hr) || parent == nullptr) {
      return FAILED(hr) ? hr : E_FAIL;
    }
    if (!EnsureWindowClasses(g_instance)) {
      return E_FAIL;
    }
    if (snapshot_path_.empty()) {
      snapshot_path_ = GetSnapshotPath();
    }
    hwnd_ = CreateWindowExW(0, kBandWindowClass, L"AI Quotas",
                            WS_CHILD | WS_VISIBLE | WS_CLIPSIBLINGS, 0, 0, 0, 0,
                            parent, nullptr, g_instance, this);
    if (hwnd_ == nullptr) {
      return HRESULT_FROM_WIN32(GetLastError());
    }
    return S_OK;
  } catch (...) {
    return E_FAIL;
  }
}

STDMETHODIMP QuotaDeskBand::GetSite(REFIID riid, void** ppvSite) {
  if (ppvSite == nullptr) {
    return E_POINTER;
  }
  *ppvSite = nullptr;
  if (site_ == nullptr) {
    return E_FAIL;
  }
  return site_->QueryInterface(riid, ppvSite);
}

STDMETHODIMP QuotaDeskBand::GetClassID(CLSID* pClsid) {
  if (pClsid == nullptr) {
    return E_POINTER;
  }
  *pClsid = kClsid;
  return S_OK;
}

STDMETHODIMP QuotaDeskBand::IsDirty() { return S_FALSE; }

STDMETHODIMP QuotaDeskBand::Load(IStream*) { return S_OK; }

STDMETHODIMP QuotaDeskBand::Save(IStream*, BOOL) { return S_OK; }

STDMETHODIMP QuotaDeskBand::GetSizeMax(ULARGE_INTEGER* pcbSize) {
  if (pcbSize == nullptr) {
    return E_POINTER;
  }
  pcbSize->QuadPart = 0;
  return S_OK;
}

void QuotaDeskBand::CloseDwInternal() {
  if (popup_ != nullptr) {
    HWND popup = popup_;
    popup_ = nullptr;
    DestroyWindow(popup);
  }
  if (hwnd_ != nullptr) {
    HWND hwnd = hwnd_;
    hwnd_ = nullptr;
    DestroyWindow(hwnd);
  }
  snapshot_ = aiq::Snapshot{};
  presentation_ = aiq::Presentation{};
  force_stale_ = false;
  show_dw_ = true;
  have_file_stamp_ = false;
  last_read_tick_ = 0;
  band_width_ = 0;
  band_height_ = kBandHeightDip;
  popup_hover_refresh_ = false;
  popup_notice_.clear();
  refresh_requested_attempt_ms_ = -1;
  refresh_requested_tick_ = 0;
  popup_hidden_tick_ = 0;
  timer_ticks_ = 0;
}

int QuotaDeskBand::Dpi() const {
  if (hwnd_ == nullptr) {
    return 96;
  }
  const UINT dpi = GetDpiForWindow(hwnd_);
  return dpi == 0 ? 96 : static_cast<int>(dpi);
}

void QuotaDeskBand::RefreshTheme() {
  const Palette next = CurrentPalette();
  if (SamePalette(next, palette_)) {
    return;
  }
  palette_ = next;
  if (hwnd_ != nullptr) {
    InvalidateRect(hwnd_, nullptr, FALSE);
  }
  if (popup_ != nullptr) {
    InvalidateRect(popup_, nullptr, FALSE);
  }
}

int QuotaDeskBand::MeasureBandWidth(const std::wstring& label, int dpi) const {
  const int pad = Scale(kBandPadDip, dpi);
  const int dot = Scale(kBandDotDip, dpi);
  const int gap = Scale(kBandGapDip, dpi);
  const int min_width = Scale(kBandMinWidthDip, dpi);
  HDC dc = GetDC(hwnd_);
  if (dc == nullptr) {
    return min_width;
  }
  HFONT font = CreateUiFont(dpi, 9, 600);
  HGDIOBJ old_font = font != nullptr ? SelectObject(dc, font) : nullptr;
  SIZE size{};
  if (!label.empty()) {
    GetTextExtentPoint32W(dc, label.c_str(), static_cast<int>(label.size()), &size);
  }
  if (old_font != nullptr) {
    SelectObject(dc, old_font);
  }
  if (font != nullptr) {
    DeleteObject(font);
  }
  ReleaseDC(hwnd_, dc);
  const int width = pad * 2 + dot + gap + static_cast<int>(size.cx);
  return std::max(min_width, width);
}

void QuotaDeskBand::ComputeBandSize() {
  const int dpi = Dpi();
  band_height_ = Scale(kBandHeightDip, dpi);
  if (presentation_.hidden) {
    band_width_ = 0;
    return;
  }
  band_width_ = MeasureBandWidth(presentation_.label, dpi);
}

void QuotaDeskBand::RefreshPresentation(bool snapshot_changed) {
  const aiq::Presentation previous = presentation_;
  presentation_ = aiq::BuildPresentation(snapshot_, NowEpochMs(), force_stale_);
  ComputeBandSize();
  const bool changed =
      previous.hidden != presentation_.hidden ||
      previous.label != presentation_.label ||
      previous.severity != presentation_.severity ||
      previous.stale != presentation_.stale ||
      previous.lowest_percent != presentation_.lowest_percent ||
      previous.has_errors != presentation_.has_errors;
  if (!changed && !snapshot_changed) {
    return;
  }
  if (hwnd_ != nullptr) {
    ApplyBandLayout();
    InvalidateRect(hwnd_, nullptr, FALSE);
  }
  if (popup_ != nullptr && IsWindowVisible(popup_)) {
    if (presentation_.hidden) {
      HidePopup();
    } else if (snapshot_changed) {
      ResizePopupIfVisible();
    } else {
      InvalidateRect(popup_, nullptr, FALSE);
    }
  }
}

bool QuotaDeskBand::LoadSnapshotFromDisk(bool force) {
  if (snapshot_path_.empty()) {
    snapshot_path_ = GetSnapshotPath();
    if (snapshot_path_.empty()) {
      return false;
    }
  }
  const ULONGLONG now = GetTickCount64();
  WIN32_FILE_ATTRIBUTE_DATA attributes{};
  const BOOL exists = GetFileAttributesExW(
      snapshot_path_.c_str(), GetFileExInfoStandard, &attributes);
  if (!exists) {
    last_read_tick_ = now;
    if (snapshot_.valid && !force_stale_) {
      force_stale_ = true;
    }
    return false;
  }

  const ULONGLONG file_bytes =
      (static_cast<ULONGLONG>(attributes.nFileSizeHigh) << 32) |
      static_cast<ULONGLONG>(attributes.nFileSizeLow);
  const bool same_stamp = have_file_stamp_ &&
                          attributes.ftLastWriteTime.dwLowDateTime ==
                              file_mtime_.dwLowDateTime &&
                          attributes.ftLastWriteTime.dwHighDateTime ==
                              file_mtime_.dwHighDateTime &&
                          attributes.nFileSizeLow == file_size_ &&
                          attributes.nFileSizeHigh == 0;
  if (!force && same_stamp && now - last_read_tick_ < kSnapshotRecheckMs) {
    return false;
  }
  last_read_tick_ = now;
  have_file_stamp_ = true;
  file_mtime_ = attributes.ftLastWriteTime;
  file_size_ = attributes.nFileSizeLow;

  bool parsed_ok = false;
  if (file_bytes <= aiq::kMaxSnapshotBytes) {
    HANDLE file = CreateFileW(
        snapshot_path_.c_str(), GENERIC_READ,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, nullptr,
        OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL | FILE_FLAG_SEQUENTIAL_SCAN, nullptr);
    if (file != INVALID_HANDLE_VALUE) {
      std::string data(static_cast<std::size_t>(file_bytes), '\0');
      DWORD bytes_read = 0;
      bool read_ok = file_bytes == 0;
      if (!read_ok) {
        read_ok = ReadFile(file, data.data(), static_cast<DWORD>(file_bytes), &bytes_read,
                           nullptr) != FALSE &&
                  bytes_read == static_cast<DWORD>(file_bytes);
      }
      CloseHandle(file);
      if (read_ok) {
        aiq::Snapshot parsed;
        if (aiq::ParseSnapshotJson(data, parsed)) {
          snapshot_ = std::move(parsed);
          force_stale_ = false;
          parsed_ok = true;
        }
      }
    }
  }

  if (!parsed_ok) {
    // Retry a corrupted/unreadable file after ~1 s, while a valid unchanged
    // file is only re-read every 10 s.
    last_read_tick_ = now > (kSnapshotRecheckMs - kSnapshotRetryMs)
                          ? now - (kSnapshotRecheckMs - kSnapshotRetryMs)
                          : 0;
    if (snapshot_.valid) {
      // Keep the last valid snapshot and mark it stale until a valid file returns.
      force_stale_ = true;
    }
  }
  return parsed_ok;
}

void QuotaDeskBand::OnTimer() {
  const bool snapshot_changed = LoadSnapshotFromDisk(false);
  RefreshPresentation(snapshot_changed);
  ++timer_ticks_;
  if (timer_ticks_ % 20 == 0) {
    RefreshTheme();
  }
  if (popup_ != nullptr && IsWindowVisible(popup_)) {
    InvalidateRect(popup_, nullptr, FALSE);
  }
}

void QuotaDeskBand::OnBandClick() {
  if (hwnd_ == nullptr || presentation_.hidden) {
    return;
  }
  if (popup_ != nullptr && IsWindowVisible(popup_)) {
    HidePopup();
    return;
  }
  if (GetTickCount64() - popup_hidden_tick_ < kPopupReopenGuardMs) {
    return;
  }
  ShowPopup();
}

void QuotaDeskBand::ApplyBandLayout() {
  if (hwnd_ == nullptr) {
    return;
  }
  const bool should_show = show_dw_ && !presentation_.hidden;
  if (should_show) {
    if (!IsWindowVisible(hwnd_)) {
      ShowWindow(hwnd_, SW_SHOWNA);
    }
  } else if (IsWindowVisible(hwnd_)) {
    ShowWindow(hwnd_, SW_HIDE);
  }

  const int width = presentation_.hidden ? 0 : band_width_;
  const int height = band_height_;
  SetWindowPos(hwnd_, nullptr, 0, 0, width, height,
               SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_NOOWNERZORDER);
  if (width > 0 && height > 0) {
    HRGN region = CreateRoundRectRgn(0, 0, width + 1, height + 1, height, height);
    if (region != nullptr) {
      if (SetWindowRgn(hwnd_, region, TRUE) == 0) {
        DeleteObject(region);
      }
    }
  } else {
    SetWindowRgn(hwnd_, nullptr, TRUE);
  }
  UpdateRebarBand(width, height);
  if (popup_ != nullptr) {
    InvalidateRect(popup_, nullptr, FALSE);
  }
}

void QuotaDeskBand::UpdateRebarBand(int width, int height) {
  if (hwnd_ == nullptr) {
    return;
  }
  HWND parent = GetParent(hwnd_);
  if (parent == nullptr) {
    return;
  }
  wchar_t class_name[64] = {};
  if (GetClassNameW(parent, class_name, ARRAYSIZE(class_name)) == 0 ||
      _wcsicmp(class_name, L"ReBarWindow32") != 0) {
    return;
  }
  const int count = static_cast<int>(SendMessageW(parent, RB_GETBANDCOUNT, 0, 0));
  for (int index = 0; index < count; ++index) {
    REBARBANDINFOW info{};
    info.cbSize = sizeof(info);
    info.fMask = RBBIM_CHILD;
    SendMessageW(parent, RB_GETBANDINFOW, static_cast<WPARAM>(index),
                 reinterpret_cast<LPARAM>(&info));
    if (info.hwndChild != hwnd_) {
      continue;
    }
    REBARBANDINFOW update{};
    update.cbSize = sizeof(update);
    update.fMask = RBBIM_SIZE | RBBIM_CHILDSIZE;
    update.cx = static_cast<UINT>(std::max(0, width));
    update.cxMinChild = static_cast<UINT>(std::max(0, width));
    update.cyMinChild = static_cast<UINT>(std::max(0, height));
    update.cyChild = static_cast<UINT>(std::max(0, height));
    update.cyMaxChild = static_cast<UINT>(std::max(0, height));
    update.cyIntegral = 1;
    SendMessageW(parent, RB_SETBANDINFOW, static_cast<WPARAM>(index),
                 reinterpret_cast<LPARAM>(&update));
    break;
  }
}

void QuotaDeskBand::PaintBand(HDC target, const RECT& client) {
  const int width = client.right - client.left;
  const int height = client.bottom - client.top;
  if (width <= 0 || height <= 0) {
    return;
  }
  HDC memory = CreateCompatibleDC(target);
  HBITMAP bitmap = CreateCompatibleBitmap(target, width, height);
  if (memory == nullptr || bitmap == nullptr) {
    if (bitmap != nullptr) {
      DeleteObject(bitmap);
    }
    if (memory != nullptr) {
      DeleteDC(memory);
    }
    return;
  }
  HGDIOBJ old_bitmap = SelectObject(memory, bitmap);
  const RECT local{0, 0, width, height};
  HBRUSH background = CreateSolidBrush(palette_.bg);
  FillRect(memory, &local, background);
  DeleteObject(background);
  if (presentation_.hidden) {
    BitBlt(target, client.left, client.top, width, height, memory, 0, 0, SRCCOPY);
    SelectObject(memory, old_bitmap);
    DeleteObject(bitmap);
    DeleteDC(memory);
    return;
  }

  HPEN border_pen = CreatePen(PS_SOLID, 1, palette_.border);
  HGDIOBJ old_pen = SelectObject(memory, border_pen);
  HGDIOBJ old_brush = SelectObject(memory, GetStockObject(NULL_BRUSH));
  RoundRect(memory, 0, 0, width, height, height, height);
  SelectObject(memory, old_brush);
  SelectObject(memory, old_pen);
  DeleteObject(border_pen);

  const int dpi = Dpi();
  const int pad = Scale(kBandPadDip, dpi);
  const int dot = Scale(kBandDotDip, dpi);
  const int gap = Scale(kBandGapDip, dpi);
  HBRUSH dot_brush = CreateSolidBrush(SeverityColor(palette_, presentation_.severity));
  HGDIOBJ old_dot_brush = SelectObject(memory, dot_brush);
  HGDIOBJ old_dot_pen = SelectObject(memory, GetStockObject(NULL_PEN));
  const int dot_x = pad;
  const int dot_y = (height - dot) / 2;
  Ellipse(memory, dot_x, dot_y, dot_x + dot, dot_y + dot);
  SelectObject(memory, old_dot_pen);
  SelectObject(memory, old_dot_brush);
  DeleteObject(dot_brush);

  HFONT font = CreateUiFont(dpi, 9, 600);
  HGDIOBJ old_font = font != nullptr ? SelectObject(memory, font) : nullptr;
  SetBkMode(memory, TRANSPARENT);
  SetTextColor(memory, palette_.text);
  RECT text_rect{pad + dot + gap, 0, width - pad, height};
  DrawTextW(memory, presentation_.label.c_str(),
            static_cast<int>(presentation_.label.size()), &text_rect,
            DT_SINGLELINE | DT_VCENTER | DT_NOPREFIX | DT_LEFT | DT_END_ELLIPSIS);
  if (old_font != nullptr) {
    SelectObject(memory, old_font);
  }
  if (font != nullptr) {
    DeleteObject(font);
  }

  BitBlt(target, client.left, client.top, width, height, memory, 0, 0, SRCCOPY);
  SelectObject(memory, old_bitmap);
  DeleteObject(bitmap);
  DeleteDC(memory);
}

RECT QuotaDeskBand::PopupButtonRect(int width, int height) const {
  const int dpi = Dpi();
  const int pad = Scale(kPopupPadDip, dpi);
  const int button_width = Scale(kPopupButtonWidthDip, dpi);
  const int button_height = Scale(kPopupButtonHeightDip, dpi);
  RECT rect{width - pad - button_width, height - pad - button_height, width - pad,
            height - pad};
  return rect;
}

int QuotaDeskBand::CountPopupRows() const {
  int rows = 0;
  if (!snapshot_.notice.empty()) {
    ++rows;
  }
  if (snapshot_.groups.empty()) {
    if (snapshot_.notice.empty()) {
      ++rows;
    }
    return rows;
  }
  for (const aiq::QuotaGroup& group : snapshot_.groups) {
    ++rows;
    if (!group.error.empty()) {
      ++rows;
    } else {
      rows += static_cast<int>(group.windows.size());
      if (!group.details.empty()) {
        ++rows;
      }
    }
  }
  return rows;
}

int QuotaDeskBand::PopupDesiredHeight(int max_height) const {
  const int dpi = Dpi();
  const int pad = Scale(kPopupPadDip, dpi);
  const int header = Scale(kPopupHeaderDip, dpi);
  const int row = Scale(kPopupRowDip, dpi);
  const int gap = Scale(20, dpi);
  const int button = Scale(kPopupButtonHeightDip, dpi);
  int desired = pad + header + CountPopupRows() * row + gap + button + pad;
  if (max_height > 0 && desired > max_height) {
    desired = max_height;
  }
  return desired;
}

void QuotaDeskBand::ComputePopupGeometry(int& x, int& y, int& width,
                                         int& height) const {
  const int dpi = Dpi();
  width = Scale(kPopupWidthDip, dpi);
  const int gap = Scale(8, dpi);
  RECT band_rect{};
  GetWindowRect(hwnd_, &band_rect);
  RECT work{0, 0, GetSystemMetrics(SM_CXSCREEN), GetSystemMetrics(SM_CYSCREEN)};
  HMONITOR monitor = MonitorFromWindow(hwnd_, MONITOR_DEFAULTTONEAREST);
  MONITORINFO monitor_info{};
  monitor_info.cbSize = sizeof(monitor_info);
  if (monitor != nullptr && GetMonitorInfoW(monitor, &monitor_info)) {
    work = monitor_info.rcWork;
  }
  const int work_height = static_cast<int>(work.bottom - work.top);
  const int work_width = static_cast<int>(work.right - work.left);
  const int max_height = std::max(1, work_height - gap * 2);
  height = PopupDesiredHeight(max_height);
  const int work_mid = work.top + work_height / 2;
  if (band_rect.top >= work_mid) {
    y = static_cast<int>(band_rect.top) - gap - height;
  } else {
    y = static_cast<int>(band_rect.bottom) + gap;
  }
  const int min_y = static_cast<int>(work.top) + gap;
  const int max_y = static_cast<int>(work.bottom) - gap - height;
  if (y < min_y) {
    y = min_y;
  }
  if (max_y >= min_y && y > max_y) {
    y = max_y;
  }
  x = static_cast<int>(band_rect.right) - width;
  const int min_x = static_cast<int>(work.left) + gap;
  const int max_x = static_cast<int>(work.right) - gap - width;
  if (x < min_x) {
    x = min_x;
  }
  if (max_x >= min_x && x > max_x) {
    x = max_x;
  }
  if (work_width <= 0) {
    x = 0;
  }
}

bool QuotaDeskBand::RequestRefreshEvent() const {
  HANDLE event = OpenEventW(EVENT_MODIFY_STATE, FALSE, kRefreshEventName);
  if (event == nullptr) {
    return false;
  }
  const BOOL signaled = SetEvent(event);
  CloseHandle(event);
  return signaled != FALSE;
}

bool QuotaDeskBand::RefreshPendingState() {
  if (refresh_requested_attempt_ms_ < 0) {
    return false;
  }
  const ULONGLONG now = GetTickCount64();
  if (now - refresh_requested_tick_ > kRefreshTimeoutMs) {
    refresh_requested_attempt_ms_ = -1;
    popup_notice_ = L"Refresh request timed out.";
    return false;
  }
  if (snapshot_.attempt_ms > refresh_requested_attempt_ms_) {
    refresh_requested_attempt_ms_ = -1;
    return false;
  }
  return true;
}

void QuotaDeskBand::HandleRefreshClick() {
  if (RefreshPendingState()) {
    return;
  }
  const std::int64_t requested_attempt = snapshot_.attempt_ms;
  if (RequestRefreshEvent()) {
    refresh_requested_attempt_ms_ = requested_attempt;
    refresh_requested_tick_ = GetTickCount64();
    popup_notice_.clear();
  } else {
    refresh_requested_attempt_ms_ = -1;
    popup_notice_ = L"Background host is not running.";
  }
  if (popup_ != nullptr) {
    InvalidateRect(popup_, nullptr, FALSE);
  }
}

void QuotaDeskBand::PaintPopup(HDC target, const RECT& client) {
  const int width = client.right - client.left;
  const int height = client.bottom - client.top;
  if (width <= 0 || height <= 0) {
    return;
  }
  HDC memory = CreateCompatibleDC(target);
  HBITMAP bitmap = CreateCompatibleBitmap(target, width, height);
  if (memory == nullptr || bitmap == nullptr) {
    if (bitmap != nullptr) {
      DeleteObject(bitmap);
    }
    if (memory != nullptr) {
      DeleteDC(memory);
    }
    return;
  }
  HGDIOBJ old_bitmap = SelectObject(memory, bitmap);
  const RECT local{0, 0, width, height};
  HBRUSH background = CreateSolidBrush(palette_.bg);
  FillRect(memory, &local, background);
  DeleteObject(background);

  HPEN border_pen = CreatePen(PS_SOLID, 1, palette_.border);
  HGDIOBJ old_pen = SelectObject(memory, border_pen);
  HGDIOBJ old_brush = SelectObject(memory, GetStockObject(NULL_BRUSH));
  Rectangle(memory, 0, 0, width, height);
  SelectObject(memory, old_brush);
  SelectObject(memory, old_pen);
  DeleteObject(border_pen);

  const bool pending = RefreshPendingState();
  const Palette palette = palette_;
  const int dpi = Dpi();
  const int pad = Scale(kPopupPadDip, dpi);
  const int header = Scale(kPopupHeaderDip, dpi);
  const int row = Scale(kPopupRowDip, dpi);
  const RECT button_rect = PopupButtonRect(width, height);
  const int content_bottom = button_rect.top - Scale(20, dpi);
  const int dot = Scale(8, dpi);

  SetBkMode(memory, TRANSPARENT);
  int y = pad;

  // Header
  {
    HFONT font = CreateUiFont(dpi, 10, 700);
    HGDIOBJ old_font = font != nullptr ? SelectObject(memory, font) : nullptr;
    SetTextColor(memory, palette.text);
    RECT rect{pad, y, width - pad, y + header};
    DrawTextW(memory, L"AI Agent Quotas", -1, &rect,
              DT_SINGLELINE | DT_VCENTER | DT_NOPREFIX | DT_LEFT);
    if (old_font != nullptr) {
      SelectObject(memory, old_font);
    }
    if (font != nullptr) {
      DeleteObject(font);
    }
  }
  y += header;

  auto draw_text_row = [&](const std::wstring& text, int left, int right,
                           COLORREF color, int point_size, int weight, UINT flags) {
    if (y + row > content_bottom) {
      y += row;
      return;
    }
    HFONT font = CreateUiFont(dpi, point_size, weight);
    HGDIOBJ old_font = font != nullptr ? SelectObject(memory, font) : nullptr;
    SetTextColor(memory, color);
    RECT rect{left, y, right, y + row};
    DrawTextW(memory, text.c_str(), static_cast<int>(text.size()), &rect,
              flags | DT_SINGLELINE | DT_VCENTER | DT_NOPREFIX | DT_END_ELLIPSIS);
    if (old_font != nullptr) {
      SelectObject(memory, old_font);
    }
    if (font != nullptr) {
      DeleteObject(font);
    }
    y += row;
  };

  if (!snapshot_.notice.empty()) {
    draw_text_row(L"! " + snapshot_.notice, pad, width - pad, palette.warning, 9, 400,
                  DT_LEFT);
  }
  if (snapshot_.groups.empty()) {
    if (snapshot_.notice.empty()) {
      std::wstring empty_text;
      if (snapshot_.updated_ms == 0) {
        empty_text = L"Loading quota data\u2026";
      } else {
        empty_text = L"No quota data.";
      }
      draw_text_row(empty_text, pad, width - pad, palette.muted, 9, 400, DT_LEFT);
    }
  } else {
    for (const aiq::QuotaGroup& group : snapshot_.groups) {
      // Group title row with threshold-colored dot.
      const int group_lowest = aiq::GroupLowestPercent(group);
      aiq::Severity group_severity = aiq::Severity::Unknown;
      if (!group.error.empty()) {
        group_severity = aiq::Severity::Warning;
      } else if (group_lowest >= 0) {
        group_severity = PercentSeverity(group_lowest);
      }
      if (y + row <= content_bottom) {
        HBRUSH dot_brush = CreateSolidBrush(SeverityColor(palette, group_severity));
        HGDIOBJ old_dot_brush = SelectObject(memory, dot_brush);
        HGDIOBJ old_dot_pen = SelectObject(memory, GetStockObject(NULL_PEN));
        const int dot_x = pad;
        const int dot_y = y + (row - dot) / 2;
        Ellipse(memory, dot_x, dot_y, dot_x + dot, dot_y + dot);
        SelectObject(memory, old_dot_pen);
        SelectObject(memory, old_dot_brush);
        DeleteObject(dot_brush);
      }
      const int indent = pad + Scale(16, dpi);
      draw_text_row(group.title, indent, width - pad, palette.text, 9, 600, DT_LEFT);
      if (!group.error.empty()) {
        draw_text_row(group.error, indent, width - pad, palette.warning, 9, 400, DT_LEFT);
        continue;
      }
      for (const aiq::QuotaWindow& window : group.windows) {
        if (y + row <= content_bottom) {
          const aiq::Severity severity = PercentSeverity(window.percent);
          const int percent_left = pad + Scale(86, dpi);
          const int percent_right = percent_left + Scale(44, dpi);
          const int reset_left = pad + Scale(136, dpi);
          const std::wstring percent_text =
              std::to_wstring(window.percent) + L"%";
          const std::wstring reset_text =
              window.reset.empty() ? std::wstring(L"") : (L"resets " + window.reset);
          // Label
          {
            HFONT font = CreateUiFont(dpi, 9, 400);
            HGDIOBJ old_font = font != nullptr ? SelectObject(memory, font) : nullptr;
            SetTextColor(memory, palette.text);
            RECT label_rect{indent, y, percent_left - Scale(6, dpi), y + row};
            DrawTextW(memory, window.label.c_str(),
                      static_cast<int>(window.label.size()), &label_rect,
                      DT_SINGLELINE | DT_VCENTER | DT_NOPREFIX | DT_LEFT |
                          DT_END_ELLIPSIS);
            if (old_font != nullptr) {
              SelectObject(memory, old_font);
            }
            if (font != nullptr) {
              DeleteObject(font);
            }
          }
          // Percent (threshold color)
          {
            HFONT font = CreateUiFont(dpi, 9, 600);
            HGDIOBJ old_font = font != nullptr ? SelectObject(memory, font) : nullptr;
            SetTextColor(memory, SeverityColor(palette, severity));
            RECT percent_rect{percent_left, y, percent_right, y + row};
            DrawTextW(memory, percent_text.c_str(),
                      static_cast<int>(percent_text.size()), &percent_rect,
                      DT_SINGLELINE | DT_VCENTER | DT_NOPREFIX | DT_RIGHT);
            if (old_font != nullptr) {
              SelectObject(memory, old_font);
            }
            if (font != nullptr) {
              DeleteObject(font);
            }
          }
          // Reset text
          if (!reset_text.empty()) {
            HFONT font = CreateUiFont(dpi, 9, 400);
            HGDIOBJ old_font = font != nullptr ? SelectObject(memory, font) : nullptr;
            SetTextColor(memory, palette.muted);
            RECT reset_rect{reset_left, y, width - pad, y + row};
            DrawTextW(memory, reset_text.c_str(),
                      static_cast<int>(reset_text.size()), &reset_rect,
                      DT_SINGLELINE | DT_VCENTER | DT_NOPREFIX | DT_LEFT |
                          DT_END_ELLIPSIS);
            if (old_font != nullptr) {
              SelectObject(memory, old_font);
            }
            if (font != nullptr) {
              DeleteObject(font);
            }
          }
        }
        y += row;
      }
      if (!group.details.empty()) {
        std::wstring details = group.details[0];
        for (std::size_t i = 1; i < group.details.size(); ++i) {
          details += L" \u00b7 ";
          details += group.details[i];
        }
        draw_text_row(details, indent, width - pad, palette.muted, 8, 400, DT_LEFT);
      }
    }
  }

  // Separator line above the footer.
  {
    const int line_y = button_rect.top - Scale(12, dpi);
    HPEN line_pen = CreatePen(PS_SOLID, 1, palette.border);
    HGDIOBJ old_line_pen = SelectObject(memory, line_pen);
    MoveToEx(memory, pad, line_y, nullptr);
    LineTo(memory, width - pad, line_y + 1);
    SelectObject(memory, old_line_pen);
    DeleteObject(line_pen);
  }

  const int footer_center = (button_rect.top + button_rect.bottom) / 2;
  std::wstring footer;
  COLORREF footer_color = palette.muted;
  if (!popup_notice_.empty()) {
    footer = popup_notice_;
    footer_color = palette.warning;
  } else {
    footer = L"Updated: " + aiq::FormatUpdated(snapshot_);
    if (presentation_.stale) {
      footer += L" \u00b7 stale";
    }
  }
  {
    HFONT font = CreateUiFont(dpi, 9, 400);
    HGDIOBJ old_font = font != nullptr ? SelectObject(memory, font) : nullptr;
    SetTextColor(memory, footer_color);
    RECT footer_rect{pad, footer_center - row / 2, button_rect.left - Scale(8, dpi),
                     footer_center + row / 2 + 1};
    DrawTextW(memory, footer.c_str(), static_cast<int>(footer.size()), &footer_rect,
              DT_SINGLELINE | DT_VCENTER | DT_NOPREFIX | DT_LEFT | DT_END_ELLIPSIS);
    if (old_font != nullptr) {
      SelectObject(memory, old_font);
    }
    if (font != nullptr) {
      DeleteObject(font);
    }
  }

  // Refresh button.
  {
    const bool hover = popup_hover_refresh_ && !pending;
    const COLORREF button_fill = pending ? palette.button
                                         : (hover ? palette.button_hover : palette.button);
    HBRUSH button_brush = CreateSolidBrush(button_fill);
    HGDIOBJ old_button_brush = SelectObject(memory, button_brush);
    HPEN button_pen = CreatePen(PS_SOLID, 1, palette.button_border);
    HGDIOBJ old_button_pen = SelectObject(memory, button_pen);
    RoundRect(memory, button_rect.left, button_rect.top, button_rect.right,
              button_rect.bottom, Scale(6, dpi), Scale(6, dpi));
    SelectObject(memory, old_button_pen);
    SelectObject(memory, old_button_brush);
    DeleteObject(button_pen);
    DeleteObject(button_brush);

    HFONT font = CreateUiFont(dpi, 9, 600);
    HGDIOBJ old_font = font != nullptr ? SelectObject(memory, font) : nullptr;
    SetTextColor(memory, pending ? palette.muted : palette.text);
    const std::wstring button_text = pending ? L"Refreshing\u2026" : L"Refresh now";
    RECT button_text_rect{button_rect.left, button_rect.top, button_rect.right,
                          button_rect.bottom};
    DrawTextW(memory, button_text.c_str(), static_cast<int>(button_text.size()),
              &button_text_rect,
              DT_SINGLELINE | DT_VCENTER | DT_CENTER | DT_NOPREFIX);
    if (old_font != nullptr) {
      SelectObject(memory, old_font);
    }
    if (font != nullptr) {
      DeleteObject(font);
    }
  }

  BitBlt(target, client.left, client.top, width, height, memory, 0, 0, SRCCOPY);
  SelectObject(memory, old_bitmap);
  DeleteObject(bitmap);
  DeleteDC(memory);
}

void QuotaDeskBand::ShowPopup() {
  if (hwnd_ == nullptr || presentation_.hidden) {
    return;
  }
  const bool snapshot_changed = LoadSnapshotFromDisk(true);
  RefreshPresentation(snapshot_changed);
  if (hwnd_ == nullptr || presentation_.hidden) {
    return;
  }
  int x = 0;
  int y = 0;
  int width = 0;
  int height = 0;
  ComputePopupGeometry(x, y, width, height);
  if (popup_ == nullptr) {
    if (!EnsureWindowClasses(g_instance)) {
      return;
    }
    popup_ = CreateWindowExW(WS_EX_TOOLWINDOW | WS_EX_TOPMOST, kPopupWindowClass,
                             L"AI Agent Quotas", WS_POPUP | WS_CLIPCHILDREN, x, y,
                             width, height, nullptr, nullptr, g_instance, this);
    if (popup_ == nullptr) {
      return;
    }
  }
  popup_hover_refresh_ = false;
  popup_notice_.clear();
  refresh_requested_attempt_ms_ = -1;
  refresh_requested_tick_ = 0;
  SetWindowPos(popup_, HWND_TOPMOST, x, y, width, height, SWP_SHOWWINDOW);
  ShowWindow(popup_, SW_SHOWNORMAL);
  SetForegroundWindow(popup_);
  SetFocus(popup_);
  InvalidateRect(popup_, nullptr, FALSE);
}

void QuotaDeskBand::HidePopup() {
  if (popup_ != nullptr && IsWindowVisible(popup_)) {
    ShowWindow(popup_, SW_HIDE);
  }
  popup_hidden_tick_ = GetTickCount64();
  popup_hover_refresh_ = false;
}

void QuotaDeskBand::ResizePopupIfVisible() {
  if (popup_ == nullptr || !IsWindowVisible(popup_)) {
    return;
  }
  int x = 0;
  int y = 0;
  int width = 0;
  int height = 0;
  ComputePopupGeometry(x, y, width, height);
  SetWindowPos(popup_, HWND_TOPMOST, x, y, width, height, SWP_NOACTIVATE);
  InvalidateRect(popup_, nullptr, FALSE);
}

LRESULT QuotaDeskBand::OnBandMessage(HWND hwnd, UINT msg, WPARAM wparam,
                                     LPARAM lparam) {
  switch (msg) {
    case WM_CREATE:
      hwnd_ = hwnd;
      palette_ = CurrentPalette();
      SetTimer(hwnd, kTimerId, kTimerIntervalMs, nullptr);
      LoadSnapshotFromDisk(true);
      RefreshPresentation(true);
      ApplyBandLayout();
      return 0;

    case WM_TIMER:
      if (wparam == kTimerId) {
        OnTimer();
        return 0;
      }
      break;

    case WM_PAINT: {
      PAINTSTRUCT paint{};
      HDC dc = BeginPaint(hwnd, &paint);
      if (dc != nullptr) {
        RECT client{};
        GetClientRect(hwnd, &client);
        PaintBand(dc, client);
        EndPaint(hwnd, &paint);
      }
      return 0;
    }

    case WM_ERASEBKGND:
      return 1;

    case WM_LBUTTONUP:
    case WM_RBUTTONUP:
      OnBandClick();
      return 0;

    case WM_SETCURSOR:
      if (LOWORD(lparam) == HTCLIENT) {
        SetCursor(LoadCursorW(nullptr, IDC_HAND));
        return TRUE;
      }
      break;

    case WM_SIZE:
      InvalidateRect(hwnd, nullptr, FALSE);
      return 0;

    case WM_DPICHANGED:
    case WM_DPICHANGED_AFTERPARENT:
    case WM_SETTINGCHANGE:
    case WM_THEMECHANGED:
      palette_ = CurrentPalette();
      RefreshPresentation(false);
      if (hwnd_ != nullptr) {
        ApplyBandLayout();
        InvalidateRect(hwnd_, nullptr, FALSE);
      }
      return 0;

    case WM_POWERBROADCAST:
      if (wparam == PBT_APMRESUMEAUTOMATIC || wparam == PBT_APMRESUMESUSPEND) {
        const bool changed = LoadSnapshotFromDisk(true);
        RefreshPresentation(changed);
        if (hwnd_ != nullptr) {
          InvalidateRect(hwnd_, nullptr, FALSE);
        }
      }
      return TRUE;

    case WM_NCDESTROY:
      KillTimer(hwnd, kTimerId);
      if (popup_ != nullptr) {
        HWND popup = popup_;
        popup_ = nullptr;
        DestroyWindow(popup);
      }
      hwnd_ = nullptr;
      SetWindowLongPtrW(hwnd, GWLP_USERDATA, 0);
      return DefWindowProcW(hwnd, msg, wparam, lparam);

    default:
      break;
  }
  return DefWindowProcW(hwnd, msg, wparam, lparam);
}

LRESULT QuotaDeskBand::OnPopupMessage(HWND hwnd, UINT msg, WPARAM wparam,
                                      LPARAM lparam) {
  switch (msg) {
    case WM_ERASEBKGND:
      return 1;

    case WM_PAINT: {
      PAINTSTRUCT paint{};
      HDC dc = BeginPaint(hwnd, &paint);
      if (dc != nullptr) {
        RECT client{};
        GetClientRect(hwnd, &client);
        PaintPopup(dc, client);
        EndPaint(hwnd, &paint);
      }
      return 0;
    }

    case WM_MOUSEMOVE: {
      RECT client{};
      GetClientRect(hwnd, &client);
      RECT button = PopupButtonRect(client.right - client.left,
                                    client.bottom - client.top);
      POINT point{GET_X_LPARAM(lparam), GET_Y_LPARAM(lparam)};
      const bool hover = PtInRect(&button, point) != FALSE;
      if (hover != popup_hover_refresh_) {
        popup_hover_refresh_ = hover;
        InvalidateRect(hwnd, nullptr, FALSE);
      }
      TRACKMOUSEEVENT tracking{};
      tracking.cbSize = sizeof(tracking);
      tracking.dwFlags = TME_LEAVE;
      tracking.hwndTrack = hwnd;
      TrackMouseEvent(&tracking);
      return 0;
    }

    case WM_MOUSELEAVE:
      if (popup_hover_refresh_) {
        popup_hover_refresh_ = false;
        InvalidateRect(hwnd, nullptr, FALSE);
      }
      return 0;

    case WM_LBUTTONUP: {
      RECT client{};
      GetClientRect(hwnd, &client);
      RECT button = PopupButtonRect(client.right - client.left,
                                    client.bottom - client.top);
      POINT point{GET_X_LPARAM(lparam), GET_Y_LPARAM(lparam)};
      if (PtInRect(&button, point)) {
        HandleRefreshClick();
      }
      return 0;
    }

    case WM_KEYDOWN:
      if (wparam == VK_ESCAPE) {
        HidePopup();
        return 0;
      }
      if (wparam == VK_RETURN || wparam == VK_SPACE) {
        HandleRefreshClick();
        return 0;
      }
      break;

    case WM_ACTIVATE:
      if (LOWORD(wparam) == WA_INACTIVE) {
        PostMessageW(hwnd, kMsgHidePopup, 0, 0);
      }
      return 0;

    case kMsgHidePopup:
      HidePopup();
      return 0;

    case WM_SETCURSOR:
      if (LOWORD(lparam) == HTCLIENT) {
        POINT point{};
        GetCursorPos(&point);
        ScreenToClient(hwnd, &point);
        RECT client{};
        GetClientRect(hwnd, &client);
        RECT button = PopupButtonRect(client.right - client.left,
                                      client.bottom - client.top);
        SetCursor(LoadCursorW(nullptr, PtInRect(&button, point) ? IDC_HAND : IDC_ARROW));
        return TRUE;
      }
      break;

    case WM_NCDESTROY:
      if (popup_ == hwnd) {
        popup_ = nullptr;
      }
      SetWindowLongPtrW(hwnd, GWLP_USERDATA, 0);
      return DefWindowProcW(hwnd, msg, wparam, lparam);

    default:
      break;
  }
  return DefWindowProcW(hwnd, msg, wparam, lparam);
}

LRESULT CALLBACK BandWndProc(HWND hwnd, UINT msg, WPARAM wparam, LPARAM lparam) {
  QuotaDeskBand* self = reinterpret_cast<QuotaDeskBand*>(
      GetWindowLongPtrW(hwnd, GWLP_USERDATA));
  if (msg == WM_NCCREATE) {
    const CREATESTRUCTW* create = reinterpret_cast<const CREATESTRUCTW*>(lparam);
    self = static_cast<QuotaDeskBand*>(create->lpCreateParams);
    SetWindowLongPtrW(hwnd, GWLP_USERDATA, reinterpret_cast<LONG_PTR>(self));
  }
  if (self == nullptr) {
    return DefWindowProcW(hwnd, msg, wparam, lparam);
  }
  try {
    return self->OnBandMessage(hwnd, msg, wparam, lparam);
  } catch (...) {
    return DefWindowProcW(hwnd, msg, wparam, lparam);
  }
}

LRESULT CALLBACK PopupWndProc(HWND hwnd, UINT msg, WPARAM wparam, LPARAM lparam) {
  QuotaDeskBand* self = reinterpret_cast<QuotaDeskBand*>(
      GetWindowLongPtrW(hwnd, GWLP_USERDATA));
  if (msg == WM_NCCREATE) {
    const CREATESTRUCTW* create = reinterpret_cast<const CREATESTRUCTW*>(lparam);
    self = static_cast<QuotaDeskBand*>(create->lpCreateParams);
    SetWindowLongPtrW(hwnd, GWLP_USERDATA, reinterpret_cast<LONG_PTR>(self));
  }
  if (self == nullptr) {
    return DefWindowProcW(hwnd, msg, wparam, lparam);
  }
  try {
    return self->OnPopupMessage(hwnd, msg, wparam, lparam);
  } catch (...) {
    return DefWindowProcW(hwnd, msg, wparam, lparam);
  }
}

bool EnsureWindowClasses(HINSTANCE instance) {
  if (g_classesRegistered) {
    return true;
  }
  WNDCLASSEXW band{};
  band.cbSize = sizeof(band);
  band.style = CS_HREDRAW | CS_VREDRAW;
  band.lpfnWndProc = BandWndProc;
  band.hInstance = instance;
  band.hCursor = LoadCursorW(nullptr, IDC_ARROW);
  band.lpszClassName = kBandWindowClass;
  if (RegisterClassExW(&band) == 0 && GetLastError() != ERROR_CLASS_ALREADY_EXISTS) {
    return false;
  }

  WNDCLASSEXW popup{};
  popup.cbSize = sizeof(popup);
  popup.style = CS_HREDRAW | CS_VREDRAW | CS_DROPSHADOW;
  popup.lpfnWndProc = PopupWndProc;
  popup.hInstance = instance;
  popup.hCursor = LoadCursorW(nullptr, IDC_ARROW);
  popup.lpszClassName = kPopupWindowClass;
  if (RegisterClassExW(&popup) == 0 && GetLastError() != ERROR_CLASS_ALREADY_EXISTS) {
    return false;
  }
  g_classesRegistered = true;
  return true;
}

class ClassFactory final : public IClassFactory {
 public:
  ClassFactory() { InterlockedIncrement(&g_serverLocks); }
  ~ClassFactory() { InterlockedDecrement(&g_serverLocks); }

  STDMETHODIMP QueryInterface(REFIID riid, void** ppv) override {
    if (ppv == nullptr) {
      return E_POINTER;
    }
    if (riid == IID_IUnknown || riid == IID_IClassFactory) {
      *ppv = static_cast<IClassFactory*>(this);
      AddRef();
      return S_OK;
    }
    *ppv = nullptr;
    return E_NOINTERFACE;
  }

  STDMETHODIMP_(ULONG) AddRef() override {
    return static_cast<ULONG>(InterlockedIncrement(&ref_count_));
  }

  STDMETHODIMP_(ULONG) Release() override {
    const LONG remaining = InterlockedDecrement(&ref_count_);
    if (remaining == 0) {
      delete this;
    }
    return static_cast<ULONG>(remaining);
  }

  STDMETHODIMP CreateInstance(IUnknown* outer, REFIID riid, void** ppv) override {
    if (ppv == nullptr) {
      return E_POINTER;
    }
    *ppv = nullptr;
    if (outer != nullptr) {
      return CLASS_E_NOAGGREGATION;
    }
    QuotaDeskBand* object = new (std::nothrow) QuotaDeskBand();
    if (object == nullptr) {
      return E_OUTOFMEMORY;
    }
    const HRESULT hr = object->QueryInterface(riid, ppv);
    object->Release();
    return hr;
  }

  STDMETHODIMP LockServer(BOOL fLock) override {
    if (fLock) {
      InterlockedIncrement(&g_serverLocks);
    } else {
      InterlockedDecrement(&g_serverLocks);
    }
    return S_OK;
  }

 private:
  LONG ref_count_ = 1;
};

}  // namespace

BOOL APIENTRY DllMain(HMODULE module, DWORD reason, LPVOID) {
  if (reason == DLL_PROCESS_ATTACH) {
    g_instance = module;
    DisableThreadLibraryCalls(module);
  }
  return TRUE;
}

extern "C" STDAPI DllCanUnloadNow() {
  const LONG objects = InterlockedCompareExchange(&g_liveObjects, 0, 0);
  const LONG locks = InterlockedCompareExchange(&g_serverLocks, 0, 0);
  return (objects == 0 && locks == 0) ? S_OK : S_FALSE;
}

extern "C" STDAPI DllGetClassObject(REFCLSID rclsid, REFIID riid, LPVOID* ppv) {
  if (ppv == nullptr) {
    return E_POINTER;
  }
  *ppv = nullptr;
  if (rclsid != kClsid) {
    return CLASS_E_CLASSNOTAVAILABLE;
  }
  ClassFactory* factory = new (std::nothrow) ClassFactory();
  if (factory == nullptr) {
    return E_OUTOFMEMORY;
  }
  const HRESULT hr = factory->QueryInterface(riid, ppv);
  factory->Release();
  return hr;
}
