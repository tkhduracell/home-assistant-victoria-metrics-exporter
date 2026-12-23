# Changelog

All notable changes to this integration. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses [Semantic Versioning](https://semver.org/). Each version's section becomes the body of its GitHub release, which the Home Assistant Marketplace shows in the update dialog.

## Unreleased

## 1.1.1 - 2026-12-23

### Security
- Changing which entities are exported and their settings (`save_entities`, `update_entity_settings`, `add_entity`, `remove_entity`) now requires an admin user. The export button in the entity dialog is shown to admins only, and the exports panel is read-only for other users.
- The exports panel escapes quotes in values it renders, so a crafted metric name or entity setting can no longer inject script into the panel.
- Text states are escaped before being written to Victoria Metrics, so a state containing quotes or line breaks can no longer add extra series. Line breaks in tags and metric names are replaced with spaces.

## 1.1.0 - 2026-12-16

### Added
- Source sensors: Home Assistant sensors backed by a Victoria Metrics PromQL/MetricsQL query (#31).
- Exports panel shows the last exported value per entity (#33).
- Home Assistant Marketplace catalog metadata: `categories` and `connectivity` in the manifest (#34).

### Changed
- Brand icons live only in `brand/`; `strings.json` removed, `translations/en.json` is the single source of UI strings (#34).

## 1.0.1 - 2026-09-07

### Fixed
- Setup retries instead of failing permanently when Victoria Metrics is unreachable (#32).

## 1.0.0 - 2026-02-18

First version. Exports entity state to Victoria Metrics over the InfluxDB line protocol, with a sidebar panel to manage exported entities, per-entity metric name overrides, attribute export, an audit log, batch interval presets and an export button in the entity more-info dialog (#1–#30).

