#pragma once
#include <stdint.h>
#include <string.h>

// A stopped/completed/limited run cannot be revived with an old motion token.
// Tokens are also consumed by accepted starts, rejecting duplicate requests.
class MotionFence {
 public:
  uint32_t epoch() const { return epoch_; }
  void advance() { if (epoch_) ++epoch_; } // Exhaustion locks starts until reset.

  static bool starts(const char *line) {
    return !strncmp(line, "V1 G", 4) || !strncmp(line, "V1 H", 4)
        || (!strncmp(line, "V1 R", 4) && strcmp(line, "V1 R0"));
  }

  bool permits(char *line) const {
    char *separator = strchr(line, '|');
    if (!separator) return false;
    *separator++ = 0;
    uint32_t value = 0;
    if (!*separator || !epoch_) return false;
    for (const char *p = separator; *p; ++p) {
      if (*p < '0' || *p > '9') return false;
      const uint8_t digit = *p - '0';
      if (value > (0xffffffffUL - digit) / 10) return false;
      value = value * 10 + digit;
    }
    return value == epoch_;
  }

 private:
  uint32_t epoch_ = 1;
};
