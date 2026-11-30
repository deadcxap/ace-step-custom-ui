# ACE-Step Custom UI

Панель для музыкальных заявок во время эфира. Стример вводит запрос, редактирует предложенные стиль и текст песни и подтверждает генерацию. Трек можно прослушать, скачать и найти позже в истории. Панель обращается к OpenRouter и отдельному серверу ACE-Step по сети.

## Развёртывание через Docker

Для панели нужен один контейнер. Образ для GitHub Container Registry будет собирать GitHub Actions. Примеры подготовлены для первого выпуска с тегом `ghcr.io/deadcxap/ace-step-custom-ui:latest`. Команды ниже предназначены для запуска после публикации образа.

1. Сохраните `compose.yaml` и `.env.example` в одном каталоге на Docker-хосте. Создайте там `.env` по примеру. Укажите адрес и ключ ACE-Step, ключ и модель OpenRouter, логин и пароль администратора. Адрес ACE-Step должен быть доступен из контейнера. [Пример настроек](.env.example)
2. Из этого каталога выполните `docker compose pull` и `docker compose up -d`.
3. Откройте порт `8000` Docker-хоста или направьте на него свой обратный прокси для доступа по HTTPS.

Именованный том `panel-data` подключён к `/data`. В нём хранятся база, треки и аудиореференсы. При обновлении контейнера используйте тот же том. [Пример Compose](compose.yaml)

## Шаблон для Unraid

Для установки через вкладку Docker в Unraid подготовлен [XML-шаблон](deploy/unraid/ace-step-custom-ui.xml). Он использует тот же образ `ghcr.io/deadcxap/ace-step-custom-ui:latest`.

1. Поместите XML на сервер Unraid в `/boot/config/plugins/dockerMan/templates-user/my-ace-step-custom-ui.xml`.
2. Откройте **Docker → Add Container** и выберите шаблон `ace-step-custom-ui`.
3. В форме контейнера заполните адрес и ключ ACE-Step, ключ и модель OpenRouter, логин и пароль администратора. Для глубины рассуждения OpenRouter по умолчанию выбрано `low`. Оба ключа и пароль маскируются при вводе.
4. Проверьте поля **Порт панели** и **Данные панели**, затем нажмите **Apply**. Открыть панель можно через **WebUI**, а изменить настройки — через **Docker → ace-step-custom-ui → Edit**.

Подробнее о настройках портов и каталогов можно прочитать в [руководстве Unraid](https://docs.unraid.net/unraid-os/using-unraid-to/run-docker-containers/managing-and-customizing-containers/).
