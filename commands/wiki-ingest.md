Сохрани знания в markdown-вики из источника: $ARGUMENTS

Определи тип источника по значению $ARGUMENTS:
- Начинается с http/https — URL, загрузи содержимое через fetch
- Начинается с ./ или / — локальный файл, прочитай его
- Пусто или "session" — сохрани текущую сессию (авто-суммаризация)

Определи scope:
- Если передан флаг --global — сохранить в ~/.claude/wiki/
- Если передан флаг --local — сохранить в ./wiki/
- Без флага: реши сам (cross-project знания → global, специфика репо → local)

Затем:
1. Проверь наличие schema.md в целевой wiki-директории. Если нет — создай директорию и базовую schema.md
2. Синтезируй контент источника в одну или несколько wiki-страниц (не копируй дословно)
3. Для каждой страницы создай .md файл с frontmatter: title, tags, created, updated, sources, scope, page_type, related; поля `verified_commit`, `verified_at`, `drift_add`, `drift_skip`, если есть, сохраняй как были
4. Обнови или создай index.cache.json
5. Добавь запись в log.jsonl: {timestamp, operation, slugs}
6. Выведи краткий отчёт: какие страницы созданы/обновлены
