# Состояние сравнения моделей

| Проверка | Статус |
| --- | --- |
| Согласие с предметными экспертами | Ожидает двух независимых разметок |
| Задержка, стоимость и валидность ответов модели | Ожидает согласования модели и бюджета |
| Абляция вакансии и резюме | Синтетические пары готовы, прогоны ожидаются |
| Проверка продуктовой пользы | Ожидает наблюдений с пользователями |

## Передать разметчикам

1. Сделайте по независимой локальной копии `synthetic-cases.jsonl` для двух экспертов. Скройте `expected_intent`, `variant`, `pair_id` и идентификатор режима, если уже есть прогоны.
2. Попросите экспертов отметить намерение, балл содержательного ответа, покрытие пунктов, фактические ошибки и обоснованность обратной связи. Рубрики закрытой части проверьте до просмотра результатов модели. Не изменяйте закрытые рубрики по итогам прогона.
3. Сохраните обе исходные разметки локально. Для CLI внесите реальные оценки в `human_scores`. Сохраните протокол согласования расхождений отдельно. Обезличенные агрегаты можно опубликовать после согласования с командой.

`synthetic-cases.jsonl` содержит 30 содержательных примеров и 12 контролей. Поле `expected_intent` описывает задуманный синтетический сценарий. Экспертных оценок в файле пока нет.

## Команды после согласования бюджета

В командах укажите фактическую общую модель в `MODEL` и положите размеченную копию в `.local/eval/labelled.jsonl`. При сравнении оформите отдельные отчёты для разработки, закрытой части и контролей. Сам оценочный набор остаётся сгруппирован по `question_id`.

```bash
python -m eval.eval_judge run --prompt eval/analyzer_baseline.txt --data .local/eval/labelled.jsonl --tag baseline --model MODEL --temperature 0 --repeats 3 --max-calls 140
python -m eval.eval_judge run --prompt sokrat/prompts/analyzer.txt --data .local/eval/labelled.jsonl --tag candidate --model MODEL --temperature 0 --repeats 3 --max-calls 140 --strip-tag
python -m eval.eval_judge report --data .local/eval/labelled.jsonl --subset holdout --md .local/eval/holdout.md --labels-verified
python -m eval.eval_judge report --data .local/eval/labelled.jsonl --subset development --md .local/eval/development.md --labels-verified
python -m eval.eval_judge report --data .local/eval/labelled.jsonl --subset controls --md .local/eval/controls.md --labels-verified
```
