# Changelog

## 1.7.3

- The plugin now always talks to the printer directly. Before, it followed the
  computer's proxy settings (the `http_proxy` variables common on Linux, or a
  system proxy on macOS and Windows), which could send requests for a printer on
  the local network to the proxy and fail with "Can't reach the printer."

## 1.7.2

- Fixed the quick resonance check failing with
  `HZ_PER_SEC must have maximum of 2.0`. The sweep now runs at 2 Hz per second.
  Klipper rejected the faster rate used in 1.7.0 and 1.7.1.

## 1.7.0 and 1.7.1

- Lane mapping: choose which Canvas lane feeds each filament when you send a print.
- Per-print options: quick resonance check, bed mesh before the print, purge old
  filament, and timelapse.
