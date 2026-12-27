## 1. Implementation

- [x] 1.1 Skip the health write for frame-less direct WebSocket endings, using the helper the HTTP bridge uses.

## 2. Verification

- [x] 2.1 Product-path regression on both WebSocket routes: frame-less endings are neutral, an upstream 1011 and a protocol error are still penalized.
