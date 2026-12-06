# Shop (выдуманный пример)

Небольшой магазин на Flask. Требуется Python 3.8.

## Запуск
```bash
pip install -r requirements.txt
pip install -r requirements-dev.txt
python run.py
```
Откройте http://localhost:5000

Через Docker:
```bash
docker compose up
```
или `docker build -t shop .`

Тесты: `make test`, фронтенд: `npm run build`.
