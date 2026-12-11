# Repository instructions

- Add a configuration setting only when users need to choose between supported behaviors. Prefer existing settings and built-in defaults for internal implementation choices.
- Remove dead or superseded code in the same change that replaces it. Update callers and remove obsolete helpers, imports, settings, and documentation. Keep compatibility code that supported callers still rely on.
- Use `sed` for targeted excerpts only. To read an entire file, use `cat` or another whole-file reader.
