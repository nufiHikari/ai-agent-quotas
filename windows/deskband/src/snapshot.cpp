#include "snapshot.h"

#include <windows.h>

#include <algorithm>
#include <limits>
#include <string_view>
#include <utility>

namespace aiq {
namespace {

constexpr int kMaxDepth = 8;
constexpr std::size_t kMaxNodes = 4096;
constexpr std::size_t kMaxRawStringBytes = 8192;

struct JsonValue {
  enum class Type { Null, Bool, Int, String, Array, Object };

  Type type = Type::Null;
  bool boolean = false;
  std::int64_t integer = 0;
  std::string string;
  std::vector<JsonValue> array;
  std::vector<std::pair<std::string, JsonValue>> object;
};

class JsonParser {
 public:
  explicit JsonParser(std::string_view text) : text_(text) {}

  bool Parse(JsonValue& out) {
    SkipWhitespace();
    if (!ParseValue(out, 0)) {
      return false;
    }
    SkipWhitespace();
    return pos_ == text_.size();
  }

 private:
  void SkipWhitespace() {
    while (pos_ < text_.size()) {
      const char c = text_[pos_];
      if (c == ' ' || c == '\t' || c == '\r' || c == '\n') {
        ++pos_;
      } else {
        break;
      }
    }
  }

  bool MatchLiteral(std::string_view literal) {
    if (text_.size() - pos_ < literal.size()) {
      return false;
    }
    if (text_.compare(pos_, literal.size(), literal) != 0) {
      return false;
    }
    pos_ += literal.size();
    return true;
  }

  bool ParseValue(JsonValue& out, int depth) {
    if (depth > kMaxDepth || ++nodes_ > kMaxNodes || pos_ >= text_.size()) {
      return false;
    }
    const char c = text_[pos_];
    switch (c) {
      case '{':
        return ParseObject(out, depth);
      case '[':
        return ParseArray(out, depth);
      case '"':
        out.type = JsonValue::Type::String;
        return ParseString(out.string);
      case 't':
        if (!MatchLiteral("true")) {
          return false;
        }
        out.type = JsonValue::Type::Bool;
        out.boolean = true;
        return true;
      case 'f':
        if (!MatchLiteral("false")) {
          return false;
        }
        out.type = JsonValue::Type::Bool;
        out.boolean = false;
        return true;
      case 'n':
        if (!MatchLiteral("null")) {
          return false;
        }
        out.type = JsonValue::Type::Null;
        return true;
      default:
        if (c >= '0' && c <= '9') {
          return ParseInteger(out);
        }
        return false;
    }
  }

  bool ParseInteger(JsonValue& out) {
    std::int64_t value = 0;
    const std::size_t start = pos_;
    while (pos_ < text_.size() && text_[pos_] >= '0' && text_[pos_] <= '9') {
      const int digit = static_cast<int>(text_[pos_] - '0');
      if (value > (std::numeric_limits<std::int64_t>::max() - digit) / 10) {
        return false;
      }
      value = value * 10 + digit;
      ++pos_;
    }
    if (pos_ == start) {
      return false;
    }
    if (pos_ < text_.size()) {
      const char next = text_[pos_];
      if (next == '.' || next == 'e' || next == 'E') {
        return false;
      }
    }
    out.type = JsonValue::Type::Int;
    out.integer = value;
    return true;
  }

  static int HexValue(char c) {
    if (c >= '0' && c <= '9') {
      return c - '0';
    }
    if (c >= 'a' && c <= 'f') {
      return c - 'a' + 10;
    }
    if (c >= 'A' && c <= 'F') {
      return c - 'A' + 10;
    }
    return -1;
  }

  bool ReadHex4(unsigned int& value) {
    if (text_.size() - pos_ < 4) {
      return false;
    }
    value = 0;
    for (int i = 0; i < 4; ++i) {
      const int digit = HexValue(text_[pos_]);
      if (digit < 0) {
        return false;
      }
      value = (value << 4) | static_cast<unsigned int>(digit);
      ++pos_;
    }
    return true;
  }

  static void AppendUtf8(unsigned int code_point, std::string& out) {
    if (code_point <= 0x7F) {
      out.push_back(static_cast<char>(code_point));
    } else if (code_point <= 0x7FF) {
      out.push_back(static_cast<char>(0xC0 | (code_point >> 6)));
      out.push_back(static_cast<char>(0x80 | (code_point & 0x3F)));
    } else if (code_point <= 0xFFFF) {
      out.push_back(static_cast<char>(0xE0 | (code_point >> 12)));
      out.push_back(static_cast<char>(0x80 | ((code_point >> 6) & 0x3F)));
      out.push_back(static_cast<char>(0x80 | (code_point & 0x3F)));
    } else {
      out.push_back(static_cast<char>(0xF0 | (code_point >> 18)));
      out.push_back(static_cast<char>(0x80 | ((code_point >> 12) & 0x3F)));
      out.push_back(static_cast<char>(0x80 | ((code_point >> 6) & 0x3F)));
      out.push_back(static_cast<char>(0x80 | (code_point & 0x3F)));
    }
  }

  bool ParseString(std::string& out) {
    if (pos_ >= text_.size() || text_[pos_] != '"') {
      return false;
    }
    ++pos_;
    out.clear();
    while (pos_ < text_.size()) {
      const unsigned char byte = static_cast<unsigned char>(text_[pos_++]);
      if (byte == '"') {
        return true;
      }
      if (byte < 0x20) {
        return false;
      }
      if (byte != '\\') {
        if (out.size() >= kMaxRawStringBytes) {
          return false;
        }
        out.push_back(static_cast<char>(byte));
        continue;
      }
      if (pos_ >= text_.size()) {
        return false;
      }
      const char escape = text_[pos_++];
      char decoded = 0;
      switch (escape) {
        case '"':
        case '\\':
        case '/':
          decoded = escape;
          break;
        case 'b':
          decoded = '\b';
          break;
        case 'f':
          decoded = '\f';
          break;
        case 'n':
          decoded = '\n';
          break;
        case 'r':
          decoded = '\r';
          break;
        case 't':
          decoded = '\t';
          break;
        case 'u': {
          unsigned int code_point = 0;
          if (!ReadHex4(code_point) || code_point == 0) {
            return false;
          }
          if (code_point >= 0xD800 && code_point <= 0xDBFF) {
            if (text_.size() - pos_ < 2 || text_[pos_] != '\\' ||
                text_[pos_ + 1] != 'u') {
              return false;
            }
            pos_ += 2;
            unsigned int low = 0;
            if (!ReadHex4(low) || low < 0xDC00 || low > 0xDFFF) {
              return false;
            }
            code_point = 0x10000 + ((code_point - 0xD800) << 10) + (low - 0xDC00);
          } else if (code_point >= 0xDC00 && code_point <= 0xDFFF) {
            return false;
          }
          if (out.size() + 4 > kMaxRawStringBytes) {
            return false;
          }
          AppendUtf8(code_point, out);
          continue;
        }
        default:
          return false;
      }
      if (out.size() >= kMaxRawStringBytes) {
        return false;
      }
      out.push_back(decoded);
    }
    return false;
  }

  bool ParseArray(JsonValue& out, int depth) {
    ++pos_;  // '['
    out.type = JsonValue::Type::Array;
    out.array.clear();
    SkipWhitespace();
    if (pos_ < text_.size() && text_[pos_] == ']') {
      ++pos_;
      return true;
    }
    for (;;) {
      JsonValue item;
      SkipWhitespace();
      if (!ParseValue(item, depth + 1)) {
        return false;
      }
      out.array.push_back(std::move(item));
      SkipWhitespace();
      if (pos_ >= text_.size()) {
        return false;
      }
      if (text_[pos_] == ',') {
        ++pos_;
        continue;
      }
      if (text_[pos_] == ']') {
        ++pos_;
        return true;
      }
      return false;
    }
  }

  bool ParseObject(JsonValue& out, int depth) {
    ++pos_;  // '{'
    out.type = JsonValue::Type::Object;
    out.object.clear();
    SkipWhitespace();
    if (pos_ < text_.size() && text_[pos_] == '}') {
      ++pos_;
      return true;
    }
    for (;;) {
      SkipWhitespace();
      std::string key;
      if (!ParseString(key)) {
        return false;
      }
      for (const auto& existing : out.object) {
        if (existing.first == key) {
          return false;
        }
      }
      SkipWhitespace();
      if (pos_ >= text_.size() || text_[pos_] != ':') {
        return false;
      }
      ++pos_;
      JsonValue value;
      SkipWhitespace();
      if (!ParseValue(value, depth + 1)) {
        return false;
      }
      out.object.emplace_back(std::move(key), std::move(value));
      SkipWhitespace();
      if (pos_ >= text_.size()) {
        return false;
      }
      if (text_[pos_] == ',') {
        ++pos_;
        continue;
      }
      if (text_[pos_] == '}') {
        ++pos_;
        return true;
      }
      return false;
    }
  }

  std::string_view text_;
  std::size_t pos_ = 0;
  std::size_t nodes_ = 0;
};

const JsonValue* FindMember(const JsonValue& object, std::string_view key) {
  if (object.type != JsonValue::Type::Object) {
    return nullptr;
  }
  for (const auto& member : object.object) {
    if (member.first == key) {
      return &member.second;
    }
  }
  return nullptr;
}

bool IsDisallowedWide(wchar_t ch) {
  const unsigned int cp = static_cast<unsigned int>(ch);
  if (cp < 0x20 || (cp >= 0x7F && cp <= 0x9F)) {
    return true;
  }
  if (cp == 0x061C || cp == 0x200E || cp == 0x200F || cp == 0x2028 ||
      cp == 0x2029 || cp == 0x200B || cp == 0xFEFF) {
    return true;
  }
  if (cp >= 0x202A && cp <= 0x202E) {
    return true;
  }
  if (cp >= 0x2066 && cp <= 0x2069) {
    return true;
  }
  return false;
}

bool IsSpaceWide(wchar_t ch) {
  const unsigned int cp = static_cast<unsigned int>(ch);
  if (cp == 0x20 || cp == 0x09) {
    return true;
  }
  if (cp == 0x00A0 || (cp >= 0x2000 && cp <= 0x200A) || cp == 0x202F ||
      cp == 0x205F || cp == 0x3000) {
    return true;
  }
  return false;
}

std::wstring Utf8ToWideStrict(const std::string& utf8) {
  if (utf8.empty()) {
    return {};
  }
  if (utf8.size() > static_cast<std::size_t>(std::numeric_limits<int>::max())) {
    return {};
  }
  const int byte_count = static_cast<int>(utf8.size());
  const int needed = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, utf8.data(),
                                         byte_count, nullptr, 0);
  if (needed <= 0) {
    return {};
  }
  std::wstring wide(static_cast<std::size_t>(needed), L'\0');
  const int written = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, utf8.data(),
                                          byte_count, wide.data(), needed);
  if (written <= 0) {
    return {};
  }
  wide.resize(static_cast<std::size_t>(written));
  return wide;
}

bool IsAsciiAlnum(wchar_t ch) {
  return (ch >= L'0' && ch <= L'9') || (ch >= L'A' && ch <= L'Z') ||
         (ch >= L'a' && ch <= L'z');
}

wchar_t LowerAscii(wchar_t ch) {
  if (ch >= L'A' && ch <= L'Z') {
    return static_cast<wchar_t>(ch - L'A' + L'a');
  }
  return ch;
}

bool MatchesIgnoreCase(const std::wstring& text, std::size_t pos,
                       std::wstring_view needle) {
  if (text.size() - pos < needle.size()) {
    return false;
  }
  for (std::size_t i = 0; i < needle.size(); ++i) {
    if (LowerAscii(text[pos + i]) != LowerAscii(needle[i])) {
      return false;
    }
  }
  return true;
}

bool IsWordBoundary(const std::wstring& text, std::size_t pos) {
  return pos == 0 || !IsAsciiAlnum(text[pos - 1]);
}

bool IsBearerTokenChar(wchar_t ch) {
  return IsAsciiAlnum(ch) || ch == L'.' || ch == L'_' || ch == L'~' ||
         ch == L'+' || ch == L'/' || ch == L'=' || ch == L'-';
}

// Defense in depth only; the Python snapshot builder already redacts secrets.
std::wstring RedactWide(const std::wstring& input) {
  std::wstring output;
  output.reserve(input.size());
  std::size_t i = 0;
  while (i < input.size()) {
    if (i + 6 <= input.size() && IsWordBoundary(input, i) &&
        MatchesIgnoreCase(input, i, L"bearer")) {
      std::size_t token_start = i + 6;
      while (token_start < input.size() &&
             (input[token_start] == L' ' || input[token_start] == L'\t')) {
        ++token_start;
      }
      if (token_start > i + 6 && token_start < input.size()) {
        std::size_t token_end = token_start;
        while (token_end < input.size() && IsBearerTokenChar(input[token_end])) {
          ++token_end;
        }
        if (token_end > token_start) {
          output.append(input, i, token_start - i);
          output.append(L"[redacted]");
          i = token_end;
          continue;
        }
      }
    }
    if (i + 9 <= input.size() && IsWordBoundary(input, i) &&
        ((input[i] == L's' && input[i + 1] == L'k') ||
         (input[i] == L'o' && input[i + 1] == L'c')) &&
        (input[i + 2] == L'-' || input[i + 2] == L'_')) {
      std::size_t end = i + 3;
      while (end < input.size() &&
             (IsAsciiAlnum(input[end]) || input[end] == L'_' || input[end] == L'-')) {
        ++end;
      }
      if (end - (i + 3) >= 6) {
        output.append(L"[redacted]");
        i = end;
        continue;
      }
    }
    if (i + 20 <= input.size() && IsWordBoundary(input, i) && input[i] == L'e' &&
        input[i + 1] == L'y' && input[i + 2] == L'J') {
      std::size_t end = i;
      std::size_t segment_length = 0;
      int dots = 0;
      bool valid = true;
      while (end < input.size()) {
        const wchar_t ch = input[end];
        if (ch == L'.') {
          if (segment_length < 6) {
            valid = false;
            break;
          }
          ++dots;
          if (dots > 2) {
            valid = false;
            break;
          }
          segment_length = 0;
          ++end;
        } else if (IsAsciiAlnum(ch) || ch == L'_' || ch == L'-') {
          ++segment_length;
          ++end;
        } else {
          break;
        }
      }
      if (valid && dots == 2 && segment_length >= 6) {
        output.append(L"[redacted]");
        i = end;
        continue;
      }
    }
    output.push_back(input[i]);
    ++i;
  }
  return output;
}

std::wstring CleanText(const std::string& utf8, std::size_t max_units) {
  const std::wstring wide = RedactWide(Utf8ToWideStrict(utf8));
  std::wstring clean;
  clean.reserve(wide.size());
  bool pending_space = false;
  for (const wchar_t ch : wide) {
    if (IsDisallowedWide(ch) || IsSpaceWide(ch)) {
      if (!clean.empty()) {
        pending_space = true;
      }
      continue;
    }
    if (pending_space) {
      clean.push_back(L' ');
      pending_space = false;
    }
    clean.push_back(ch);
  }
  if (max_units == 0) {
    return {};
  }
  if (clean.size() > max_units) {
    if (max_units == 1) {
      clean.assign(1, L'\u2026');
    } else {
      clean.resize(max_units - 1);
      while (!clean.empty() && IsSpaceWide(clean.back())) {
        clean.pop_back();
      }
      if (!clean.empty()) {
        const unsigned int last = static_cast<unsigned int>(clean.back());
        if (last >= 0xD800 && last <= 0xDBFF) {
          clean.pop_back();
        }
      }
      clean.push_back(L'\u2026');
    }
  }
  return clean;
}

bool ReadStringMember(const JsonValue& object, std::string_view key,
                      std::string& out, bool required = false) {
  const JsonValue* value = FindMember(object, key);
  if (value == nullptr) {
    out.clear();
    return !required;
  }
  if (value->type != JsonValue::Type::String) {
    return false;
  }
  out = value->string;
  return true;
}

bool ReadIntMember(const JsonValue& object, std::string_view key,
                   std::int64_t& out, bool required = false) {
  const JsonValue* value = FindMember(object, key);
  if (value == nullptr) {
    return !required;
  }
  if (value->type != JsonValue::Type::Int) {
    return false;
  }
  out = value->integer;
  return true;
}

bool ReadBoolMember(const JsonValue& object, std::string_view key, bool& out,
                    bool required = false) {
  const JsonValue* value = FindMember(object, key);
  if (value == nullptr) {
    out = false;
    return !required;
  }
  if (value->type != JsonValue::Type::Bool) {
    return false;
  }
  out = value->boolean;
  return true;
}

bool ParseGroup(const JsonValue& value, QuotaGroup& out) {
  if (value.type != JsonValue::Type::Object) {
    return false;
  }
  std::string title;
  std::string error;
  if (!ReadStringMember(value, "title", title, true) ||
      !ReadStringMember(value, "error", error)) {
    return false;
  }
  out.title = CleanText(title, kMaxTitleUnits);
  if (out.title.empty()) {
    out.title = L"Provider";
  }
  out.error = CleanText(error, kMaxErrorUnits);

  const JsonValue* details = FindMember(value, "details");
  if (details != nullptr) {
    if (details->type != JsonValue::Type::Array) {
      return false;
    }
    for (const JsonValue& item : details->array) {
      if (out.details.size() >= kMaxDetails) {
        break;
      }
      if (item.type != JsonValue::Type::String) {
        return false;
      }
      std::wstring detail = CleanText(item.string, kMaxDetailUnits);
      if (!detail.empty()) {
        out.details.push_back(std::move(detail));
      }
    }
  }

  const JsonValue* windows = FindMember(value, "windows");
  if (windows != nullptr) {
    if (windows->type != JsonValue::Type::Array) {
      return false;
    }
    for (const JsonValue& item : windows->array) {
      if (out.windows.size() >= kMaxWindowsPerGroup) {
        break;
      }
      if (item.type != JsonValue::Type::Object) {
        return false;
      }
      std::string label;
      std::string reset;
      std::int64_t percent = 0;
      if (!ReadStringMember(item, "label", label, true) ||
          !ReadStringMember(item, "reset", reset) ||
          !ReadIntMember(item, "percent", percent, true)) {
        return false;
      }
      QuotaWindow window;
      window.label = CleanText(label, kMaxLabelUnits);
      if (window.label.empty()) {
        continue;
      }
      const std::int64_t clamped = std::max<std::int64_t>(0, std::min<std::int64_t>(100, percent));
      window.percent = static_cast<int>(clamped);
      window.reset = CleanText(reset, kMaxResetUnits);
      if (window.reset.empty()) {
        window.reset = L"\u2014";
      }
      out.windows.push_back(std::move(window));
    }
  }
  return true;
}

}  // namespace

bool ParseSnapshotJson(const std::string& utf8, Snapshot& out) {
  JsonParser parser(utf8);
  JsonValue root;
  if (!parser.Parse(root) || root.type != JsonValue::Type::Object) {
    return false;
  }

  const JsonValue* version = FindMember(root, "version");
  if (version == nullptr || version->type != JsonValue::Type::Int ||
      version->integer != kSnapshotVersion) {
    return false;
  }

  Snapshot result;
  if (!ReadBoolMember(root, "visible", result.visible, true)) {
    return false;
  }
  std::int64_t updated_ms = 0;
  std::int64_t attempt_ms = 0;
  std::int64_t stale_after = 900;
  if (!ReadIntMember(root, "updated_ms", updated_ms) ||
      !ReadIntMember(root, "attempt_ms", attempt_ms) ||
      !ReadIntMember(root, "stale_after_seconds", stale_after) ||
      !ReadBoolMember(root, "stale", result.stale)) {
    return false;
  }
  result.updated_ms = std::max<std::int64_t>(0, updated_ms);
  result.attempt_ms = std::max<std::int64_t>(0, attempt_ms);
  result.stale_after_seconds = static_cast<int>(
      std::max<std::int64_t>(1, std::min<std::int64_t>(86400, stale_after)));

  std::string updated_text;
  std::string notice;
  if (!ReadStringMember(root, "updated_text", updated_text) ||
      !ReadStringMember(root, "notice", notice)) {
    return false;
  }
  result.updated_text = CleanText(updated_text, kMaxUpdatedTextUnits);
  result.notice = CleanText(notice, kMaxNoticeUnits);

  const JsonValue* lowest = FindMember(root, "lowest_percent");
  if (lowest != nullptr) {
    result.summary_present = true;
    if (lowest->type == JsonValue::Type::Null) {
      result.lowest_percent = -1;
    } else if (lowest->type == JsonValue::Type::Int) {
      result.lowest_percent = static_cast<int>(
          std::max<std::int64_t>(0, std::min<std::int64_t>(100, lowest->integer)));
    } else {
      return false;
    }
  }
  const JsonValue* has_errors = FindMember(root, "has_errors");
  if (has_errors != nullptr) {
    if (has_errors->type != JsonValue::Type::Bool) {
      return false;
    }
    result.has_errors = has_errors->boolean;
  }

  const JsonValue* groups = FindMember(root, "groups");
  if (groups != nullptr) {
    if (groups->type != JsonValue::Type::Array) {
      return false;
    }
    for (const JsonValue& item : groups->array) {
      if (result.groups.size() >= kMaxGroups) {
        break;
      }
      QuotaGroup group;
      if (!ParseGroup(item, group)) {
        return false;
      }
      result.groups.push_back(std::move(group));
    }
  }

  result.valid = true;
  out = std::move(result);
  return true;
}

}  // namespace aiq
