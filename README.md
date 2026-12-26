# Прогрев iPhone

Локальная страница на Маке. Она смотрит ленту, рилсы и поиск в Instagram на своём iPhone по кабелю. Сайт Instagram здесь не открывается.

Лицензия MIT.

## Что нужно

- Mac
- iPhone по USB. Телефон доверяет этому Mac, режим разработчика включён, экран разблокирован
- [pymobiledevice3](https://github.com/doronz88/pymobiledevice3)
- Swift, он уже есть в Xcode Command Line Tools

Путь к pymobiledevice3 в `warmup.swift` стоит как `/Library/Frameworks/Python.framework/Versions/3.12/bin/pymobiledevice3`. Если у тебя другой, поправь константу `pmd`.

## Запуск

```bash
swiftc -O -framework AppKit -framework CoreGraphics -o warmup warmup.swift
python3 web/server.py
```

Страница: http://127.0.0.1:8765/

Кнопка «Запустить» берёт числа ленты, рилсов и поиска. Слова уходят в поиск. Каждый кадр прогона остаётся в ленте «Все кадры».

## Как греет

- Лайк на каждый третий новый кадр, если сердце ещё не красное
- Двойной тап в разные точки картинки
- Комментарии и подписки не ставятся
- В конце нажимает вкладку ленты, чтобы не оставить ролик крутиться
