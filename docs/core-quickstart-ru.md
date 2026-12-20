# APatch Core для разработчика

APatch связывает требование, разрешённые изменения и проверку результата. Если вы хотите работать с планом и результатами через браузер, установите [APatch Studio](https://github.com/petro1eum/apatch-studio-oss). Studio сама установит Core. Для подписи ответа инструмента в Python достаточно [TrustChain](https://github.com/petro1eum/trust_chain/blob/main/QUICK_START.md).

## Проверка установки

Нужны Python 3.10 или новее и macOS либо Linux. Откройте отдельную копию знакомого Git-проекта. Команды установки создают окружение за пределами проекта.

```bash
python3 -m venv ~/.venvs/apatch-core
source ~/.venvs/apatch-core/bin/activate
python -m pip install "apatch[mcp]==0.8.58"
python -m pip check
apatch --version
apatch doctor --target-dir . --json
apatch spec list --target-dir .
```

Ожидаемая версия — `0.8.58`. Сверьте `python_executable` и `workspace` с окружением и проектом. В `enforcement` виден режим контроля. В `mcp_health` указано, удалось ли запустить настроенный процесс. В новом проекте конфигурация MCP и список спецификаций могут отсутствовать. Доступность инструментов дополнительно проверяют в самом редакторе. Отчёт может содержать локальные пути, поэтому перед публикацией удалите из него чувствительные данные.

## Как проверить задание до запуска

Например, экспортёр CSV теряет последнюю строку без завершающего перевода строки. Договоритесь о двух входных файлах и ожидаемом порядке строк в обоих результатах. Выделите для изменений только экспортёр. Передайте контроль над тестами и образцами проверяющему.

Опишите проверку в [спецификации](spec-authoring.md) и возьмите её идентификатор из `apatch spec list`. Для пробы в отдельном пустом Git-проекте создайте файл `docs/specs/SPEC-EXPORT-1.md` со следующим содержимым.

```markdown
# SPEC-EXPORT-1 CSV export

## R1 Keep the last row (verify: python -m unittest discover -s tests -p test_export.py)
Export both input rows in order with and without a final newline.
Only exporter.py may change. The reviewer owns tests/test_export.py.
```

```bash
apatch spec list --target-dir .
apatch spec lint --spec SPEC-EXPORT-1
apatch spec run --spec SPEC-EXPORT-1 --dry-run
```

В списке появится `SPEC-EXPORT-1`. Ожидайте `PASS SPEC-EXPORT-1` и этап `discover` для `R1`. Предпросмотр может создать служебные записи в `.apatch/`. Для реального запуска понадобятся сам экспортёр, тест и настроенные ограничения на запись. Если план требует подтверждения предыдущего задания, проверьте его и результаты обязательных тестов. До выполнения сверьте разрешённые файлы, команды тестирования и режим контроля. Режим аудита фиксирует действия. Для ограничения изменений нужны [настроенные правила](governed-runtime-invariants.md) и выполнение через Core.

После запуска проверьте версию требования, фактические изменения и результаты тестов. Подпись помогает проверить происхождение записи. Заказчик отдельно рассматривает [согласованные файлы](https://github.com/petro1eum/apatch-studio-oss/blob/main/docs/GETTING-STARTED.md#delivering-files-to-a-customer) и решает, принять ли работу.

[Подключение MCP](mcp_setup.md) · [Исполняемые спецификации](executable-specs.md) · [Проверка релиза](oss-verification.md) · [Документация](README.md)
