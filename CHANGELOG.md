# Changelog

## 1.9.0

- Redesigned setup window. Each filament now has its own card with a nozzle drawing that fills with the colour of the lane you pick, the nozzle temperature it was sliced for, and a row of lane buttons.
- The header shows the print time, filament weight, layer count, number of filament changes and bed temperature, plus the printer name and its state.
- "Auto match colours" moved under the cards. Nothing about how the plugin works has changed.

## 1.8.1

- Exporting G-code with a Centauri profile that has no printer address now says why the setup window didn't open and what to set, once per session. Before, it did nothing, which looked like a plugin that wasn't working.

## 1.8.0

- New setup window. Each filament gets a card with a button for every Canvas lane, showing the spool colour and material, so you pick a lane with one click instead of a dropdown. Options are cards with switches, and the buttons sit in a bar at the bottom.
- The window follows light and dark mode and is a little larger, so four filaments fit with scrolling.
- Nothing about how the plugin works has changed.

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
