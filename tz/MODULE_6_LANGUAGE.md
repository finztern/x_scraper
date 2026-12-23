# MODULE 6 — language: не детектить в парсере

Репозиторий: https://github.com/finztern/x_scraper

## Факт

Парсер **не** запускает langdetect/fastText. Сейчас в `src/mapper.py`:

```python
"language": raw.lang or "und",
```

то есть копируется поле `legacy.lang` из ответа X (часто кривое/`und`), либо подставляется `"und"`.

Реальное определение языка делает **collector** (`pipeline_exd`): `_detect_lang(content)` и маршрутизация en / translate / drop. Поле `language` с парсера на эти решения **не влияет**.

## Задача

1. **Не добавлять** локальный langdetect / fasttext / любые модели языка в x_scraper.
2. Поле `language` в item для collector:
   - **предпочтительно убрать** из исходящего JSON (collector сам детектит);
   - либо оставлять только если в ответе X есть непустой `lang` и он не `und` — без выдумывания;
   - никогда не писать свой `"und"` как «мы определили».
3. README: одна фраза — «язык определяет collector пайплайна; парсер язык не детектит».
4. Тесты: item после map не обязан содержать `language`; если ключ есть — только значение из X, не `"und"`-заглушка от нас.
5. Не менять author (уже сырой id), Docker, URL-dedup, scheduler, mapper-фильтры кроме language.

## Вне скоупа

- Свой langdetect в парсере
- Фильтрация по языку на стороне парсера (это collector + LANG_FILTER)

## Критерии

- [ ] Нет зависимости langdetect в requirements.txt парсера
- [ ] Нет выдуманного language
- [ ] pytest зелёный
- [ ] README обновлён

Пуш в main или ветку `language-passthrough`.