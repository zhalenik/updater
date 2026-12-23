# Локальный декодер

В браузере работает изолированный Worker, использующий только линейные форматы. Видеокадры не отправляются на сервер. Сборка не требуется для установки Updater, готовый файл входит в репозиторий.

Для обновления из этой папки выполните

```sh
pnpm install --ignore-scripts --frozen-lockfile
pnpm exec esbuild reader.js --bundle --platform=browser --target=es2019 --minify --legal-comments=none --outfile=../../static/vendor/barcode-reader.js '--banner:js=/*! Updater barcode reader based on ZXing JS 0.23.0 (Apache-2.0). See barcode-NOTICE.txt. */'
```

При смене версии проверьте лицензии и обновите `static/vendor/barcode-NOTICE.txt`. Автопроверка в `tests/test_scanner.py` использует синтетические образцы и Node.js.
