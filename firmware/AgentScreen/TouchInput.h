#pragma once

#include <cstdlib>

#include "TouchMapping.h"

class TouchInput {
 public:
  static constexpr uint32_t kReleaseMs = 180;  // Without any report from the panel.
  static constexpr uint32_t kHoldMs = 800;
  static constexpr uint32_t kDoubleTapMs = 240;
  static constexpr int kMoveDistance = 36;  // A resting finger drifts less than this.

  // The panel can report a release for a moment while the finger still rests on it.
  explicit TouchInput(int16_t width, uint8_t releaseDebounceMs)
      : width_(width), releaseDebounceMs_(releaseDebounceMs) {}

  bool down() const { return down_; }

  void cancel() {
    down_ = false;
    releasePending_ = false;
    pendingTap_ = Gesture::None;
  }

  void start(uint32_t now, int16_t x, int16_t y, bool woke) {
    down_ = true;
    consumed_ = woke;
    releasePending_ = false;
    startedAt_ = lastContact_ = now;
    startX_ = endX_ = x;
    startY_ = endY_ = y;
    moved_ = false;
    if (woke) pendingTap_ = Gesture::None;
  }

  Gesture sample(uint32_t now, int16_t x, int16_t y) {
    lastContact_ = now;
    releasePending_ = false;
    endX_ = x;
    endY_ = y;
    moved_ |= abs(x - startX_) >= kMoveDistance || abs(y - startY_) >= kMoveDistance;
    if (!consumed_ && !moved_ && now - startedAt_ >= kHoldMs) {
      consumed_ = true;
      return Gesture::Hold;
    }
    return Gesture::None;
  }

  Gesture tick(uint32_t now, bool doubleTapEnabled, uint8_t deadZone = TouchMapping::kDefaultDeadZone) {
    if (pendingTap_ != Gesture::None && now - lastTap_ >= kDoubleTapMs) pendingTap_ = Gesture::None;
    if (!down_ || now - lastContact_ < kReleaseMs) return Gesture::None;
    return release(lastContact_, doubleTapEnabled, deadZone);
  }

  Gesture reportRelease(uint32_t now, bool doubleTapEnabled, uint8_t deadZone) {
    if (!down_) return Gesture::None;
    if (!releasePending_) {
      releasePending_ = true;
      releaseSince_ = now;
    }
    if (now - releaseSince_ < releaseDebounceMs_) return Gesture::None;
    return release(releaseSince_, doubleTapEnabled, deadZone);
  }

  Gesture release(uint32_t now, bool doubleTapEnabled, uint8_t deadZone = TouchMapping::kDefaultDeadZone) {
    if (!down_) return Gesture::None;
    down_ = false;
    if (consumed_) return Gesture::None;

    const int dx = endX_ - startX_;
    const int dy = endY_ - startY_;
    if (abs(dy) >= kMoveDistance && abs(dy) * 4 > abs(dx) * 5) {
      return dy < 0 ? Gesture::Up : Gesture::Down;
    }
    if (abs(dx) >= kMoveDistance && abs(dx) * 4 > abs(dy) * 5) {
      return dx < 0 ? Gesture::Left : Gesture::Right;
    }
    if (moved_) return Gesture::None;
    const int position = startX_ * 200;
    const Gesture tap = position < width_ * (100 - deadZone) ? Gesture::TapLeft
                      : position >= width_ * (100 + deadZone) ? Gesture::TapRight : Gesture::Tap;
    if (!doubleTapEnabled) {
      pendingTap_ = Gesture::None;
      return tap;
    }
    // A tap acts at once instead of waiting out the double-tap window. A second tap in
    // the same zone within the window then reports DoubleTap, whose action follows.
    if (pendingTap_ == tap && now - lastTap_ < kDoubleTapMs) {
      pendingTap_ = Gesture::None;
      return Gesture::DoubleTap;
    }
    pendingTap_ = tap;
    lastTap_ = now;
    return tap;
  }

 private:
  bool down_ = false;
  bool consumed_ = false;
  bool moved_ = false;
  bool releasePending_ = false;
  const int16_t width_;
  const uint8_t releaseDebounceMs_;
  Gesture pendingTap_ = Gesture::None;
  uint32_t startedAt_ = 0;
  uint32_t lastContact_ = 0;
  uint32_t lastTap_ = 0;
  uint32_t releaseSince_ = 0;
  int16_t startX_ = 0;
  int16_t startY_ = 0;
  int16_t endX_ = 0;
  int16_t endY_ = 0;
};
