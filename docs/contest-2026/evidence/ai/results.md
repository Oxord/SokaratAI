# Состояние сравнения моделей

| Проверка | Статус |
| --- | --- |
| Согласие с предметными экспертами | Ожидает двух независимых разметок |
| Задержка, стоимость и валидность ответов модели | Ожидает согласования модели и бюджета |
| Абляция вакансии и резюме | Синтетические пары готовы, прогоны ожидаются |
| Проверка продуктовой пользы | Ожидает наблюдений с пользователями |

## Передать разметчикам

Воспользуйтесь [локальным инструментом разметки команды](https://github.com/Oxord/SokaratAI/blob/bfea8ff/docs/contest-2026/evidence/features/evaluation-workbench.md), доступным в этой ветке. Создайте `.local/eval/` и выполните три команды:

```bash
python -m eval.workbench prepare docs/contest-2026/evidence/ai/synthetic-cases.jsonl .local/eval/project.json
python -m eval.workbench packet .local/eval/project.json a .local/eval/packet-a.json
python -m eval.workbench packet .local/eval/project.json b .local/eval/packet-b.json
```

Передайте каждому из двух технических экспертов только его пакет. Эксперт запускает `python -m eval.workbench review ПАКЕТ.json ОЦЕНКИ.json`, отмечает намерение, балл и покрытие пунктов. Просите записывать фактические ошибки и замечания по обоснованности обратной связи в отдельный локальный файл с идентификаторами пакета. Рубрики закрытой части проверьте до просмотра результатов модели. После получения двух исходных разметок выполните `queue`, разберите расхождения и экспортируйте согласованный набор в `.local/eval/labelled.jsonl` флагом `--confirm-human`. Обезличенные агрегаты можно публиковать после согласования с командой.

`synthetic-cases.jsonl` содержит 30 содержательных примеров и 12 контролей. Поле `expected_intent` описывает задуманный синтетический сценарий. Экспертных оценок в файле пока нет.

## Команды после согласования бюджета

В репозитории есть настройки [AnyModel](https://github.com/Oxord/SokaratAI/blob/50869be18c0ee1a8a85bbde0672c1f5234fdd16d/sokrat/config.py): `https://anymodel.org/v1`, техническая модель `cc/claude-sonnet-5`, общая `ds/deepseek-v4-flash`. В рабочей среде для замеров нужны `LLM_PROVIDER=anymodel` и тестовый `ANYMODEL_API_KEY` в окружении или локальном `.env`. Укажите одну согласованную фактическую модель для обеих серий. Подтверждённый денежный потолок и живые результаты пока не зафиксированы.

В командах укажите фактическую общую модель в `MODEL` и положите размеченную копию в `.local/eval/labelled.jsonl`. При сравнении оформите отдельные отчёты для разработки, закрытой части и контролей. Сам оценочный набор остаётся сгруппирован по `question_id`.

```bash
python -m eval.eval_judge run --prompt eval/analyzer_baseline.txt --data .local/eval/labelled.jsonl --tag baseline --model MODEL --temperature 0 --repeats 3 --max-calls 140
python -m eval.eval_judge run --prompt sokrat/prompts/analyzer.txt --data .local/eval/labelled.jsonl --tag candidate --model MODEL --temperature 0 --repeats 3 --max-calls 140 --strip-tag
python -m eval.eval_judge report --data .local/eval/labelled.jsonl --subset holdout --md .local/eval/holdout.md --labels-verified
python -m eval.eval_judge report --data .local/eval/labelled.jsonl --subset development --md .local/eval/development.md --labels-verified
python -m eval.eval_judge report --data .local/eval/labelled.jsonl --subset controls --md .local/eval/controls.md --labels-verified
```

Отчёт показывает матрицу intent и Macro-F1 по одному решению на сообщение. Отсутствие результата или равенство голосов отмечается как `unresolved`. Доли валидных ответов, повторов и сверенных цитат содержат числитель и знаменатель. Задержка измеряется на пример вместе с повтором. p95 берётся методом ближайшего ранга, поэтому на малой выборке чувствителен к одному медленному запросу.

Для оценки стоимости добавьте к `report` параметр `--pricing .local/eval/pricing.json`. JSON содержит `currency`, `as_of`, `source` и `models`. В `models` каждому фактически обслужившему модельному ID соответствуют `input_per_million`, `output_per_million` и, при отдельной цене кеша, `cached_input_per_million`. Используйте тариф с датой и ссылкой на первоисточник. При частичных данных о токенах отчёт показывает стоимость только известных прогонов и указывает их долю. После прерывания лимит учитывает записанные вызовы. Для учёта вызовов, которые оборвались до записи, задайте потолок на стороне провайдера.
