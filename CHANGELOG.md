# Changelog

## 2.2.0 — GitHub-ready release

- Removed the hard-coded `I:\Movies` default path. Users choose their own library root on first launch.
- Added a first-run prompt when no library path has been configured.
- Added a Windows launcher that creates an isolated `.venv` and installs project requirements.
- Added complete Persian and English documentation.
- Added `.gitignore` rules for the TMDB token, local settings, virtual environments, and generated files.
- Added an explicit AI-assisted development disclosure in the README.
- Preserved strict title and exact-year matching and linked category-folder behavior.

## 2.1.0

- Added directory-junction category indexes for Directors, Actors, Collections, and Genres.
- Added TMDB metadata extraction and manual category metadata editing.
- Added JSON metadata caching and CSV processing reports.
- Preserved one physical movie folder under `Movies` and avoided duplicate video copies.
