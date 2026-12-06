# Сервис разбора репозитория (эпизод 73, пример, образ не собирался). Только стандартная библиотека Python.
FROM python:3.12-slim
RUN useradd --create-home --uid 10001 app
WORKDIR /app
COPY core.py service.py ./
USER app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
EXPOSE 9000
CMD ["python", "/app/service.py"]
