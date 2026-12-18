### Changed
- The full harness and the instruction edition now share one version number (6.1.0). The edition's manifest takes its version from the full harness instead of a fixed stamp.
- The marketplace lists only `dt` and points at the full harness. The jump from 5.11.3 to 6.1.0 has no breaking change; it only moves the full harness above the edition's old 6.0.x numbers.

### Added
- `tests/test_marketplace_listing.py` fails when a second plugin is listed, the listing version is stale, or any plugin folder carries a higher version than the listing.
