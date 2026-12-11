# Еженедельная сверка документации с кодом и уборка рабочих копий

Спек: chat-memory `docs/specs/2026-12-11-ezhenedelnaya-sverka.md`; план: `docs/plans/2026-12-11-ezhenedelnaya-sverka/plan.md`.

Каждый понедельник в 03:17 (launchd `com.evgenij.sverka`, под `caffeinate -i`; Мак спал — при пробуждении; вторник и среда — повтор, только если на этой неделе модель не отработала) дирижёр `sverka.py`:

1. проверяет рубильник `OFF`, сеть, `gh auth`, расход пятичасового окна (больше 50 % — модель пропускается);
2. описывает репозитории в `~/gemini/antigravity/scratch/*` с `origin` и коммитами с прошлой сверки (всё из `origin/<ветка>`);
3. по проектам с `.sverka.json` (в `origin`) запускает модель (`claude -p --model sonnet`, без Bash, без коннекторов,
   только файлы выгрузки) на документы, задетые кодом: внутренние правит и вливает сам, тексты для людей — черновик PR
   и карточка (не больше 10 открытых на все проекты);
4. убирает рабочие копии по критерию `/clean-mac` (`clean-mac/audit.py`), если копия не рабочая папка запущенного процесса
   и в ней нет правок 48 часов; проекты с `"mode": "dry"` или `"cleanup": false` — только список;
5. пишет отчёт `reports/<дата>.md`; напоминание на iPhone — если есть карточки, ошибки, слияния или удаления, иначе только уведомление Мака.

Выгрузки для модели и временные копии — `~/Library/Caches/sverka/` (вне `~/.claude`).

Карточки — на странице http://127.0.0.1:8779/ (launchd `com.evgenij.sverka-page`): `1` да (влить после проверок),
`2` нет (закрыть, больше не предлагать), `3` поправлю (закрыть, комментарий — модели следующей ночью).

## Команды

```bash
/usr/bin/python3 -I ~/.claude/tools/sverka/sverka.py run --dry --only chat-memory   # пробный запуск руками
/usr/bin/python3 -I ~/.claude/tools/sverka/sverka.py run --no-model                   # без модели (0 $)
/usr/bin/python3 -I ~/.claude/tools/sverka/sverka.py status
/usr/bin/python3 -I -m unittest discover -s ~/.claude/tools/sverka/tests -p 'test_*.py'
```

## Рубильники

• всё: `touch ~/.claude/tools/sverka/OFF` (или `launchctl bootout gui/$(id -u)/com.evgenij.sverka`);

• режим: `config.json` → `"mode": "dry"` (только отчёт везде; так с выкатки) / `"live"`;

• проект: `.sverka.json` → `"enabled": false`, `"mode": "dry"`, `"people": false`, `"cleanup": false`; удалить файл —
  останется бесплатная часть (wiki-drift в отчёте и уборка).

Не откатывается само: влитые PR (revert), удалённые рабочие копии (ветки остались: `git worktree add <путь> <ветка>`),
отметки `verified_*`, закрытые по «нет» черновики PR.

## Грабли

• Bash модели не даём: правило `Bash(git log *)` пропустило `git log --output=../leak.txt` (запись вне папки, 11.12.2026).

• Модель неверно докладывает о правах (сказала «denied» про выполненный `git status`) — верим событию `init` и
  `permission_denials`, не её словам.

• `--allowedTools` забирает все слова после себя — промпт идёт через stdin.

• `gh`, `claude` — в `~/.local/bin`, у launchd не в PATH: полные пути в `config.json`/коде, PATH в plist.

• Основные папки стоят без ветки на старых коммитах — всё читается из `origin/<ветка>`.

• Проценты окна (`usage/limits.sh`) берут ключ входа из связки; ночью он мог истечь — тогда «не получены», модель идёт.

• Патчи и ветки — от sha `origin`, снятого в начале (не от имени ветки): иначе чужие свежие коммиты попадали в PR с обратным знаком (рецензия 11.12.2026, R1).

• Рецензия плана: chat-memory `docs/plans/2026-12-11-ezhenedelnaya-sverka/self-review.md`, сценарии воспроизведения — `review/repro.py` там же.

> В форке: инструменту нужны `tools/clean-mac/audit.py` (критерий уборки) и `tools/wiki-drift/drift.py` (wiki-drift); тесты от них не зависят.
