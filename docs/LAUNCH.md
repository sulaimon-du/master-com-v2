# Запуск UstoiMan: пошаговая инструкция

Для кого: для владельца, который не программист. Идите по шагам сверху вниз, ничего не пропуская.
Каждую команду копируйте целиком из серого блока и вставляйте в терминал.

Решения, на которых стоит эта инструкция: `docs/DECISIONS.md` R-031. Устройство сервера: `docs/INFRASTRUCTURE.md`, раздел «Production».

## Важные правила

- **Секреты никуда не пишем.** Пароли, ключи и токены живут только в файле `.env.prod` на сервере и в вашем менеджере паролей. Никогда не вставляйте их в чат (в том числе в чат с Claude), в GitHub, в письма и на скриншоты. В этой инструкции названы только **имена** переменных, без значений.
- **Ключ резервных копий (`age`) живёт только у вас.** Его закрытая часть никогда не попадает на сервер.
- Если что-то пошло не так, остановитесь и посмотрите раздел 14 «Если что-то сломалось».
- Команды на сервере выполняются от пользователя `ustoiman` в папке `~/ustoiman`, если не сказано иначе.

## Порядок шагов (почему именно такой)

1. Сначала покупки, DNS, хранилища R2, почта Brevo, Telegram-бот и Google (разделы 1–6): всё это даёт значения для `.env.prod`.
2. **Хранилище для резервных копий (раздел 3) и ключ `age` (раздел 8) нужны до первого запуска.** Без переменных `BACKUP_*` и `AGE_RECIPIENT` сервер откажется запускаться: любая команда `docker compose` остановится с сообщением `set ... in .env.prod`. Так задумано: сайт никогда не работает без резервных копий.
3. Сервер (раздел 7), `.env.prod` (раздел 9), первый запуск и проверки (раздел 10).
4. После первой ночной (или ручной) резервной копии — **обязательная** проверка восстановления на настоящем R2 (раздел 12). Без неё запуск не закончен.

## Содержание

0. Что можно сделать уже сейчас, без сервера и домена
1. Что купить
2. DNS в Cloudflare
3. Хранилища Cloudflare R2
4. Почта Brevo
5. Telegram-бот для production
6. Вход через Google
7. Настройка сервера
8. Ключ резервных копий `age`
9. Файл `.env.prod`
10. Первый запуск и проверки
11. Админ и импорт мастеров из CSV
12. Проверка восстановления на настоящем R2 (обязательно)
13. Повседневная работа: обновления, откат, резервные копии
14. Если что-то сломалось
15. Проверка восстановления (запись локального теста)
16. Чек-лист запуска

---

## 0. Что можно сделать уже сейчас, без сервера и домена

Эти шаги не ждут покупки. Когда сервер и домен появятся, останется меньше половины работы.

1. **Ключ резервных копий `age`** — раздел 8.
2. **Cloudflare R2** — раздел 3: два хранилища и три токена. Домен `media.ustoiman.tj` пока не подключайте.
3. **Brevo** — раздел 4, пункты 1 и 5: регистрация и SMTP-ключ. Домен и отправителя добавите позже.
4. **Telegram-бот** — раздел 5, пункты 1 и 2.
5. **Sentry** — отдельный проект для production, его DSN.
6. **Оповещение о неудачной копии** — раздел 13.5.
7. **Google** (раздел 6) лучше отложить: Google захочет проверить домен.
8. **Файл настроек.** На своём компьютере, в папке репозитория (нужен Docker):

   ```bash
   ./deploy/env.sh new ~/ustoiman-prod/.env.prod
   nano ~/ustoiman-prod/.env.prod
   ./deploy/env.sh check ~/ustoiman-prod/.env.prod
   ./deploy/env.sh live ~/ustoiman-prod/.env.prod
   ```

   - `new` создаёт файл и сам придумывает шесть случайных секретов.
   - `nano`: впишите значения из шагов 1–6 (таблица — в разделе 9).
   - `check` перечисляет, что пусто или похоже на ошибку. Показывает только имена, не значения. Пока нет Google, он будет называть `GOOGLE_...` — это нормально.
   - `live` по-настоящему пробует почту (вход без отправки письма), бота и оба хранилища. До покупки домена ожидается один `FAIL`: `R2 photos, public address`.
   - Файл лежит **вне** папки репозитория. Сохраните его копию в менеджере паролей.

## 1. Что купить

1. **Сервер:** Hetzner Cloud, тариф **CX22** (2 vCPU, 4 ГБ памяти). Если Hetzner переименовал тариф, берите ближайший такой же по памяти. Расположение — **Германия** (Falkenstein или Nuremberg): так написано в политике конфиденциальности (§6).
2. **Домен:** `ustoiman.tj`.
   - Домены `.tj` продают аккредитованные регистраторы. Перед покупкой уточните у регистратора:
     - какие документы нужны владельцу (правила зоны `.tj` могут требовать данные или документы владельца);
     - **можно ли поменять NS-серверы на Cloudflare** (это нужно для раздела 2);
     - сколько стоит продление и когда оно.
   - Если регистратор не разрешает менять NS-серверы, используйте запасной путь из раздела 2.
3. Бесплатные аккаунты: Cloudflare (DNS и R2), Brevo (почта). Sentry уже есть (организация в EU, R-024).

Если домен будет другим, его нужно поменять только в одной строке `SITE_DOMAIN` в `.env.prod` (и в тексте политики, см. раздел 16).

## 2. DNS в Cloudflare

Зачем: Cloudflare бесплатно держит DNS-записи домена, раздаёт фото с адреса `media.ustoiman.tj` и проверяет записи для почты.

1. Cloudflare → **Add a site** → `ustoiman.tj` → план **Free**.
2. Cloudflare покажет два NS-сервера. Впишите их у регистратора домена вместо его собственных. Ждите, пока Cloudflare напишет, что сайт активен (от минут до суток).
3. Записи (Cloudflare → `ustoiman.tj` → DNS → Records). IP-адреса сервера появятся в разделе 7, эти две записи можно добавить потом:

   | Тип | Имя | Значение | Proxy |
   |---|---|---|---|
   | A | `@` | IPv4-адрес сервера | **DNS only (серое облако)** |
   | AAAA | `@` | IPv6-адрес сервера | **DNS only (серое облако)** |

   - **Облако должно быть серым.** Посетители должны приходить прямо на сервер: так сайт видит их настоящие адреса для ограничений частоты запросов, а сертификат HTTPS получает сам Caddy. Оранжевое облако сломает это (R-019, R-031).
   - Запись `www` не создавайте: на сервере нет сайта для `www.ustoiman.tj`. Если он нужен, это отдельное изменение кода.
4. Запись `media` создаётся сама, когда вы подключаете домен к хранилищу фото (раздел 3). У неё облако оранжевое — так и должно быть, фото раздаёт Cloudflare.
5. Записи для почты Brevo (SPF, DKIM, DMARC) добавляются в разделе 4.

**Запасной путь, если NS поменять нельзя.**
- Записи A и AAAA создайте у регистратора.
- Фото будут открываться с адреса `r2.dev` хранилища (раздел 3, пункт «Public access → r2.dev»), а не с `media.ustoiman.tj`. Cloudflare ограничивает скорость `r2.dev`, это подходит только для небольшой нагрузки.
- В `.env.prod` тогда `R2_PUBLIC_URL` — адрес `r2.dev`.
- Адрес `media.ustoiman.tj` упомянут в политике конфиденциальности. Попросите разработчика поменять его в `app/templates/pages/legal/facts.html` (`media_host`) и поднять `TERMS_VERSION`.
- Записи для почты (раздел 4) тоже создаются у регистратора.

## 3. Хранилища Cloudflare R2

Два хранилища (bucket), оба в **юрисдикции EU**. Каждый токен доступа открывает только своё хранилище.

1. Cloudflare → **R2 Object Storage** (при первом входе Cloudflare попросит подключить тарифный план R2; бесплатного объёма хватает на старт).
2. **Хранилище фото:** Create bucket → имя, например `ustoiman-media` → Location: **Specify jurisdiction → European Union (EU)** → Create.
   - Settings → **Custom Domains** → Connect domain → `media.ustoiman.tj`. Cloudflare сам создаст запись DNS.
   - (Только для запасного пути из раздела 2: Settings → Public access → **r2.dev** → Allow.)
3. **Хранилище копий:** Create bucket → имя, например `ustoiman-backups` → тоже **European Union (EU)**. **Никакого публичного доступа**, никаких доменов.
4. **Токены** (R2 → Manage API tokens → Create API token). Для каждого: Permissions **Object Read & Write**, «Specify bucket(s)» → ровно одно хранилище.
   - Токен **для сайта** — только `ustoiman-media`. Его значения пойдут в `R2_ACCESS_KEY_ID` и `R2_SECRET_ACCESS_KEY`. Его получают сайт и `worker` (`worker` удаляет файлы удалённых фото), но не бот.
   - Токен **для резервных копий** — только `ustoiman-backups`. Его значения пойдут в `BACKUP_ACCESS_KEY_ID` и `BACKUP_SECRET_ACCESS_KEY`. Только запись R2 не умеет, а удалять копии старше 14 дней нужно, поэтому «Read & Write».
   - Третий токен, **Object Read only** на `ustoiman-backups`, — для проверки восстановления на вашем компьютере (раздел 12). Так на вашем компьютере не лежит ключ, который может удалять копии.
   - Cloudflare показывает секретный ключ **один раз**. Сразу сохраните его в менеджер паролей.
   - Ни один из этих токенов не может удалить само хранилище.
5. **Адрес API (endpoint)** для хранилищ в EU: `https://<account id>.eu.r2.cloudflarestorage.com` (обратите внимание на `.eu.`). Он нужен в `R2_ENDPOINT` и `BACKUP_S3_ENDPOINT`. Account ID виден на странице R2 справа.

## 4. Почта Brevo

Без почты не работают подтверждение email, сброс пароля и ответы на вопросы гостей. **Сайт и worker не запустятся без настроек SMTP:** ошибка назовёт недостающие переменные.

1. Зарегистрируйтесь на brevo.com (бесплатный план: 300 писем в день).
2. **Senders, Domains & Dedicated IPs → Domains → Add a domain** → `ustoiman.tj` → способ «вручную» (manually).
3. Brevo покажет записи. Добавьте каждую в Cloudflare (DNS → Records) **точно так, как показывает Brevo** (тип, имя, значение):
   - код подтверждения (`brevo-code`, TXT);
   - **DKIM** (одна или две записи);
   - **SPF** (TXT на `@`, если Brevo его показывает; обычно `v=spf1 include:spf.brevo.com ~all`). На домене должна быть **только одна** SPF-запись: если такая уже есть, добавьте `include:spf.brevo.com` в неё, а не вторую запись;
   - **DMARC** (TXT на `_dmarc`). Для начала подходит `v=DMARC1; p=none;`.
   - Облако у этих записей не важно (у TXT его нет). Нажмите в Brevo **Authenticate / Verify**, пока все записи не станут зелёными.
4. **Senders → Add a sender:** имя `UstoiMan`, адрес `no-reply@ustoiman.tj`.
5. **SMTP & API → SMTP → Generate a new SMTP key.** Login, который показывает Brevo, — это `SMTP_USER`, сам ключ — `SMTP_PASSWORD` (показывается один раз, сохраните в менеджер паролей).
6. Остальное в `.env.prod` уже заполнено для Brevo: `SMTP_HOST` (`smtp-relay.brevo.com`), `SMTP_PORT=587`, `SMTP_SECURITY=starttls`, `EMAIL_FROM=UstoiMan <no-reply@ustoiman.tj>`.
7. `EMAIL_REPLY_TO` — ящик, куда попадут ответы на наши письма (например, почта поддержки). На `no-reply@` никто не читает.

## 5. Telegram-бот для production

Нужен **новый** бот, отдельный от staging и от бота для разработки (один бот — одно окружение).

1. В Telegram откройте @BotFather → `/newbot` → имя `UstoiMan` → username, например `UstoiManBot`.
2. Username (без `@`) — это `TELEGRAM_BOT_USERNAME`. Токен, который выдал BotFather, — `TELEGRAM_BOT_TOKEN` (секрет).
3. `TELEGRAM_WEBHOOK_SECRET` — случайная строка, которую Telegram присылает с каждым сообщением боту. Она создаётся сама (раздел 9).
4. **Webhook в production.** Адрес webhook вручную задавать не нужно: бот сам регистрирует `https://ustoiman.tj/telegram/webhook` при каждом запуске (он собирается из `SITE_DOMAIN`). Caddy отправляет этот адрес в контейнер `bot`. Проверка — в разделе 10.
5. **`/setdomain`.** BotFather → `/setdomain` → выберите бота → `ustoiman.tj`. Это домен для Telegram Login Widget. Сейчас сайт входит через бота, а не через виджет (R-021 D1), поэтому шаг не обязателен, но он безвреден и пригодится, если виджет когда-нибудь включат.
6. По желанию: `/setdescription`, `/setuserpic` (логотип), `/setabouttext`.

## 6. Вход через Google

1. Google Cloud Console → проект (можно новый, `UstoiMan`) → **APIs & Services → OAuth consent screen**:
   - название приложения `UstoiMan`, почта поддержки;
   - Authorized domains: `ustoiman.tj`;
   - ссылки: `https://ustoiman.tj/privacy` и `https://ustoiman.tj/terms`;
   - статус публикации — **In production** (иначе войти смогут только тестовые пользователи).
2. **Credentials → Create credentials → OAuth client ID** → тип **Web application** → имя `UstoiMan production`.
   - **Authorized redirect URIs:** ровно `https://ustoiman.tj/auth/google/callback`.
   - Authorized JavaScript origins можно не заполнять.
3. Client ID — `GOOGLE_CLIENT_ID`, Client secret — `GOOGLE_CLIENT_SECRET` (секрет).
4. Клиент staging не трогайте: у него свой адрес возврата.

## 7. Настройка сервера

### 7.1 Создать сервер

1. На **своём компьютере**, если ещё нет SSH-ключа:

   ```bash
   ssh-keygen -t ed25519
   cat ~/.ssh/id_ed25519.pub
   ```

   Вторая команда показывает **открытый** ключ, его можно копировать в Hetzner.
2. Hetzner Cloud → проект → **Add server**:
   - Location: Falkenstein или Nuremberg (Германия);
   - Image: **Ubuntu 24.04**;
   - Type: **CX22**;
   - Networking: **Public IPv4 и Public IPv6 — оба включены** (IPv6 обязателен: посетители с IPv6 должны приходить со своими адресами);
   - SSH keys: добавьте открытый ключ из пункта 1;
   - Name: `ustoiman-1`.
3. Запишите IPv4 и IPv6 адреса сервера. Добавьте их в Cloudflare (раздел 2, записи A и AAAA, серое облако).

### 7.2 Настройка одной командой

На **своём компьютере**, в папке репозитория:

```bash
scp deploy/server-setup.sh root@<IPv4 сервера>:
ssh -t root@<IPv4 сервера> bash server-setup.sh
```

Скрипт занимает несколько минут и один раз попросит придумать пароль пользователя `ustoiman` (он нужен для `sudo`; сохраните его в менеджере паролей). Что он делает:
- обновляет систему и включает автоматические обновления безопасности;
- создаёт пользователя `ustoiman` с вашим SSH-ключом;
- открывает наружу только SSH, 80 и 443, всё остальное закрывает (база данных наружу не открыта);
- ставит `fail2ban`: кто подбирает вход по SSH, получает бан на 1 час, потом на 24 часа, потом на 7 дней;
- добавляет 2 ГБ файла подкачки, чтобы сборке сайта хватало памяти;
- ставит Docker и проверяет, что он не старше версии 27 (это нужно для IPv6);
- создаёт ключ **только для чтения** для GitHub;
- в самом конце разрешает вход только по ключу и только пользователю `ustoiman`, без пароля и без root.

Перед последним шагом скрипт спросит `did it work?`. Не закрывая это окно, откройте **второй** терминал и выполните `ssh ustoiman@<IPv4 сервера>`. Если вошли без пароля, напечатайте в первом окне `yes`. Если нет, нажмите Enter: вход останется как был, и можно разобраться.

Если скрипт остановился с `setup: ERROR`, прочитайте строку, исправьте и повторите **те же две команды**: до строки `== done` вход от `root` продолжает работать. После `== done` скрипт больше не нужен.

### 7.3 Вход на сервер

Дальше всегда: `ssh ustoiman@<IPv4 сервера>`. От `root` войти больше нельзя.

### 7.4 Проверить Docker и IPv6

```bash
docker version --format '{{.Server.Version}}'
ip -6 addr show scope global
```

- Первая команда должна показать **27** или больше.
- Вторая должна показать IPv6-адрес (`inet6 2a01:...`). Если пусто — IPv6 не включён в Hetzner (раздел 7.1).

**Второй замок: Hetzner Firewall** (бесплатно). Hetzner Cloud → Firewalls → **Create Firewall**. Входящие правила (Inbound), источник `Any IPv4, Any IPv6`:
- TCP `22`, TCP `80`, TCP `443`, UDP `443`, и ещё протокол ICMP.

Исходящие (Outbound) не трогайте. В поле «Apply to» выберите `ustoiman-1`. Он закрывает порты ещё до сервера, даже если на сервере что-то откроют по ошибке.

### 7.5 Код сайта

Репозиторий закрытый, поэтому серверу нужен ключ **только для чтения** (deploy key). Его создал скрипт из раздела 7.2; показать ещё раз: `cat ~/.ssh/github_deploy.pub`.

GitHub → репозиторий → Settings → **Deploy keys → Add deploy key** → вставьте показанный ключ, галочку «Allow write access» **не ставьте**.

```bash
git clone git@github.com:sulaimon-du/master-com-v2.git ~/ustoiman
cd ~/ustoiman
```

При первом `git clone` появится вопрос `Are you sure you want to continue connecting`. Отпечаток ключа (`ED25519 key fingerprint`) должен совпадать с тем, что опубликован на странице GitHub «GitHub's SSH key fingerprints». Совпал — напечатайте `yes`.

## 8. Ключ резервных копий `age`

Резервные копии шифруются **открытым** ключом на сервере. Расшифровать их можно только **закрытым** ключом, который есть только у вас. Если сервер или хранилище украдут, копии прочитать нельзя.

На **своём компьютере** (не на сервере):

```bash
sudo apt install age        # macOS: brew install age
mkdir -m 700 ~/ustoiman-age
age-keygen -o ~/ustoiman-age/identity.txt
chmod 600 ~/ustoiman-age/identity.txt
```

- Команда напишет `Public key: age1...`. Эта строка — открытый ключ, она идёт в `AGE_RECIPIENT` в `.env.prod`. Её можно не прятать.
- Файл `identity.txt` — **закрытый ключ** (`AGE-SECRET-KEY-...`). Сделайте две копии в разных местах (например, менеджер паролей и флешка в надёжном месте). **Потеряли ключ — все копии бесполезны.**
- Никогда не копируйте `identity.txt` на сервер.

## 9. Файл `.env.prod`

**Если файл уже готов** (раздел 0), скопируйте его со своего компьютера и потом удалите там рабочую копию (запасная остаётся в менеджере паролей):

```bash
scp ~/ustoiman-prod/.env.prod ustoiman@<IPv4 сервера>:ustoiman/.env.prod
```

**Если нет**, создайте его на сервере:

```bash
cd ~/ustoiman
./deploy/env.sh new
nano .env.prod
```

В обоих случаях проверьте файл на сервере:

```bash
cd ~/ustoiman
./deploy/env.sh check
./deploy/env.sh live
```

`check` должен закончиться словами `env: OK`, а в выводе `live` не должно быть строк `FAIL`. Обе команды показывают только имена переменных, никогда значения.

Секреты с пометкой «создан автоматически» уже заполнены командой `new`, их не трогайте.

| Переменная | Что это | Откуда взять |
|---|---|---|
| `SITE_DOMAIN` | домен сайта, единственное место, где он записан | `ustoiman.tj` |
| `POSTGRES_USER`, `POSTGRES_DB` | имя пользователя и базы | оставьте `ustoiman` |
| `POSTGRES_PASSWORD` | пароль базы | создан автоматически. Не меняйте после первого запуска: база запомнит первый |
| `SECRET_KEY` | ключ сайта, не короче 32 символов | создан автоматически |
| `ADMIN_CODE_SECRET` | ключ кодов входа админа | создан автоматически |
| `ADMIN_ENTRY_KEY` | секретная часть адреса входа в админку (раздел 11.1) | создан автоматически. Если адрес узнал чужой, впишите новый (`openssl rand -hex 32`) и выполните `./deploy/deploy.sh` |
| `BLOCKLIST_SECRET` | ключ списка запрета повторного импорта | создан автоматически. **Никогда не меняйте его после запуска** (иначе удалённые люди смогут попасть в импорт снова) |
| `LOG_LEVEL` | подробность журналов | `INFO` |
| `CLIENT_IP_HEADER` | **оставьте пустым** | посетители приходят прямо на Caddy; со значением сайт откажется запускаться |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | вход через Google | раздел 6 |
| `TELEGRAM_BOT_USERNAME`, `TELEGRAM_BOT_TOKEN` | бот | раздел 5 |
| `TELEGRAM_WEBHOOK_SECRET` | секрет webhook | создан автоматически |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_SECURITY` | сервер почты | `smtp-relay.brevo.com`, `587`, `starttls` (раздел 4) |
| `SMTP_USER`, `SMTP_PASSWORD` | логин и SMTP-ключ Brevo | раздел 4 |
| `EMAIL_FROM` | отправитель | оставьте `UstoiMan <no-reply@ustoiman.tj>` |
| `EMAIL_REPLY_TO` | куда отвечать на письма | ваш ящик поддержки |
| `UPLOADS_ENABLED` | загрузка фото | `true` |
| `R2_ENDPOINT` | адрес API R2 (EU) | раздел 3, пункт 5 |
| `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY` | токен сайта | раздел 3, токен «для сайта» |
| `R2_BUCKET` | хранилище фото | например `ustoiman-media` |
| `R2_PUBLIC_URL` | откуда открываются фото | `https://media.ustoiman.tj` (или адрес `r2.dev` на запасном пути) |
| `SENTRY_DSN` | отчёты об ошибках | Sentry → проект → Client Keys (DSN). Лучше отдельный проект для production, чтобы ошибки staging не смешивались |
| `BACKUP_S3_ENDPOINT` | адрес API R2 (EU) | тот же, что `R2_ENDPOINT` |
| `BACKUP_BUCKET` | хранилище копий | например `ustoiman-backups` |
| `BACKUP_ACCESS_KEY_ID`, `BACKUP_SECRET_ACCESS_KEY` | токен копий | раздел 3, токен «для резервных копий» |
| `BACKUP_PING_URL` | оповещение о неудачной копии (по желанию, но советуем) | раздел 13.5 |
| `AGE_RECIPIENT` | открытый ключ `age1...` | раздел 8 |

Где живут значения:
- рабочая копия — только `~/ustoiman/.env.prod` на сервере (права `600`, в git не попадает);
- запасная копия всего файла — в вашем менеджере паролей. Если сервер пропадёт, без неё не восстановить `BLOCKLIST_SECRET` и остальные ключи.

## 10. Первый запуск и проверки

### 10.1 Перед запуском

```bash
cd ~/ustoiman
docker run --rm -v "$PWD/deploy/Caddyfile:/etc/caddy/Caddyfile:ro" -e SITE_DOMAIN=ustoiman.tj caddy:2.10.2-alpine caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
docker compose -f compose.prod.yml --env-file .env.prod config --quiet && echo "compose OK"
```

- Первая команда должна закончиться словами `Valid configuration`. Это одноразовая проверка файла Caddy на сервере (разработчик проверил тот же файл 2026-12-03, результат был тот же).
- Вторая — напечатать `compose OK`. Если она пишет `set ... in .env.prod`, заполните названную переменную.
- Проверьте, что записи A и AAAA в Cloudflare уже указывают на сервер и облако серое: Caddy получает сертификат HTTPS при первом запуске и для этого домен должен вести на сервер.

### 10.2 Запуск

```bash
./deploy/deploy.sh
```

Первый запуск собирает образы (5–15 минут). Скрипт сам: обновляет код, собирает образы, делает резервную копию (при первом запуске базы ещё нет, он так и пишет: `no database volume yet (first deploy)`), применяет миграции, загружает справочники, перестраивает поиск, запускает службы, ждёт, пока сайт ответит, и проверяет, что `bot` и `worker` работают и не перезапускаются. В конце: `deploy: == done: ... is live`.

```bash
docker compose -f compose.prod.yml --env-file .env.prod ps
```

Должны работать `caddy`, `web`, `bot`, `worker`, `db`, `backup`; у всех, кроме `worker`, — `(healthy)`. Сразу после запуска некоторые службы ещё показывают `(health: starting)`: `backup` становится `(healthy)` за несколько секунд, `web` и `bot` — в течение минуты. Повторите `ps` через минуту.

### 10.3 Проверки после запуска

Отмечайте по порядку:

1. `https://ustoiman.tj` открывается, в браузере замок. `http://ustoiman.tj` перенаправляет на `https`.
2. `https://ustoiman.tj/health/ready` показывает `{"status":"ok","database":"ok"}`.
3. Это production, а не staging (на своём компьютере):

   ```bash
   curl -sI https://ustoiman.tj | grep -i -E "strict-transport|x-robots"
   curl -s https://ustoiman.tj/robots.txt
   ```

   Есть строка `strict-transport-security`, **нет** `x-robots-tag`; `robots.txt` разрешает индексацию и указывает на `sitemap.xml`.
4. **Лишние порты закрыты.** На сервере:

   ```bash
   cd ~/ustoiman && sudo ./deploy/check-ports.sh server
   ```

   На своём компьютере, в папке репозитория (меньше минуты):

   ```bash
   ./deploy/check-ports.sh outside <IPv4 сервера>
   ```

   Обе команды должны закончиться словами `ports: OK`. Иначе они называют открытый порт.
5. **Почта:** зарегистрируйтесь на сайте по email. Письмо должно прийти (проверьте «Спам»). В Gmail: письмо → «Показать оригинал» → SPF, DKIM и DMARC = `PASS`. Затем «Забыли пароль» — письмо тоже приходит.
6. **Telegram:** на сервере `docker compose -f compose.prod.yml --env-file .env.prod logs bot | grep "webhook set"` показывает строку `bot webhook set`. Напишите боту `/start` — он отвечает. Привяжите Telegram к аккаунту из пункта 5: нажмите «Да» в боте, он пришлёт код из 8 цифр, введите код на той странице сайта, где начали привязку. Затем выйдите и войдите через Telegram. Если бот молчит после первого запуска (сертификат ещё получался), выполните `docker compose -f compose.prod.yml --env-file .env.prod restart bot`.
7. **Google:** войдите через Google.
8. **Фото:** создайте анкету мастера, загрузите фото. Адрес картинки (правый клик → «Открыть изображение в новой вкладке») начинается с `https://media.ustoiman.tj/`.
9. **Подделанный X-Forwarded-For не помогает обойти ограничения** (на своём компьютере, после пункта 7):

   ```bash
   for i in $(seq 1 32); do curl -s -o /dev/null -w "%{http_code} " -H "X-Forwarded-For: 203.0.113.$i" https://ustoiman.tj/auth/google/start; done; echo
   ```

   Ожидается: сначала `303` (около 30 раз; меньше, если вы только что входили через Google), потом только `429`. Если `429` так и не появился — сайт верит подделанному заголовку, **не запускайтесь**, сообщите разработчику. После проверки вход через Google с вашего адреса заблокирован на 15 минут — это нормально.
10. **Посетитель с IPv6 виден под своим адресом.** На своём компьютере (сеть должна поддерживать IPv6; мобильный интернет обычно поддерживает):

    ```bash
    curl -6 -s https://ifconfig.co
    openssl s_client -6 -connect ustoiman.tj:443 -quiet
    ```

    Первая команда печатает ваш IPv6-адрес. Вторая держит соединение открытым; пока оно открыто, на сервере:

    ```bash
    docker compose -f compose.prod.yml --env-file .env.prod exec caddy netstat -tn | grep ":443 "
    ```

    В списке должен быть **ваш** IPv6-адрес. Если вместо него `172.30.0.1` или `fd00:30::1` — IPv6 на сервере работает неправильно (Docker старше 27 или IPv6 выключен), все IPv6-посетители будут делить одно ограничение. Закройте `openssl` клавишами Ctrl+C.
11. **Первая резервная копия** (не ждите ночи):

    ```bash
    docker compose -f compose.prod.yml --env-file .env.prod run --rm --no-deps backup backup.sh
    docker compose -f compose.prod.yml --env-file .env.prod run --rm --no-deps backup python3 /opt/ustoiman-backup/backup/s3_backup.py list
    ```

    Последняя строка первой команды: `backup: done db/ustoiman-....dump.age`. Затем — **сразу раздел 12**.
12. **Sentry:** в проекте production нет новых ошибок; через сутки проверьте снова.

## 11. Админ и импорт мастеров из CSV

### 11.1 Сделать себя админом

Нужен аккаунт на сайте с привязанным Telegram (раздел 10.3, пункт 6): код входа в админку приходит в Telegram.

```bash
cd ~/ustoiman
docker compose -f compose.prod.yml --env-file .env.prod run --rm web python -m app.cli admin grant <ваш email>
```

Команда дважды спросит новый пароль админа (он же станет паролем аккаунта на сайте). 
**Адрес входа секретный.** Посмотрите ключ на сервере:

```bash
grep '^ADMIN_ENTRY_KEY=' ~/ustoiman/.env.prod
```

Откройте `https://ustoiman.tj/admin/enter/<ключ>` на своём компьютере и на телефоне. Откроется вход: email, пароль, код из Telegram. Браузер запоминается на 30 дней, и каждый вход продлевает этот срок. Без этой ссылки `/admin/signin` показывает обычную ошибку 404.

- Сохраните ссылку в менеджере паролей, никому не присылайте.
- Браузер, который открыл эту ссылку, сайт пускает всегда, даже если ваш адрес попал под бан из-за соседа.
- Три раза ошиблись в ссылке — ваш адрес получит бан на 1 час (как снять: раздел 14.3).

Если заблокировались или код не приходит — те же команды, что на staging (`docs/INFRASTRUCTURE.md`, «Admin sign-in»), только в форме:

```bash
docker compose -f compose.prod.yml --env-file .env.prod run --rm web python -m app.cli admin unlock <email> --ip <ваш IP-адрес>
docker compose -f compose.prod.yml --env-file .env.prod run --rm web python -m app.cli admin emergency-code <email>
```

### 11.2 Импорт CSV

1. Production стартует с пустой базой: только справочники (города, районы, специальности). Никаких демо-аккаунтов и данных со staging.
2. Файл CSV: UTF-8, не больше 2 МБ и 500 строк, колонки `name, specialty, city, district, phone, source_url`. Только то, что мастер сам опубликовал открыто (R-015, R-016).
3. `https://ustoiman.tj/admin/imports` → загрузите файл → проверьте таблицу предпросмотра → подтвердите или отмените.
4. Импортированные анкеты помечены «Не подтверждено мастером»; на них работают «Позвонить» и «Удалить мои данные».

## 12. Проверка восстановления на настоящем R2 (обязательно)

**Обязательный шаг запуска.** Резервная копия, которую ни разу не восстановили, — не копия. Локальный тест (раздел 15) проверил скрипты на MinIO; этот шаг проверяет ваше настоящее хранилище, ваш токен и ваш ключ. Делается на **вашем компьютере** (там лежит закрытый ключ), один раз после первой копии и потом раз в несколько месяцев.

Нужны: Docker, копия репозитория (`git clone`), ключ из раздела 8.

1. Файл с доступом к хранилищу копий, **токен только для чтения** из раздела 3:

   ```bash
   nano ~/ustoiman-age/backup.env
   chmod 600 ~/ustoiman-age/backup.env
   ```

   Внутри четыре строки `ИМЯ=значение`: `BACKUP_S3_ENDPOINT`, `BACKUP_BUCKET`, `BACKUP_ACCESS_KEY_ID`, `BACKUP_SECRET_ACCESS_KEY` (ключи — от токена «Read only»).
2. Образ для восстановления и пустая база для проверки (в папке репозитория):

   ```bash
   docker build -t ustoiman-backup -f deploy/backup/Dockerfile deploy
   docker network create ustoiman-restore
   docker run -d --name ustoiman-restore-db --network ustoiman-restore -e POSTGRES_USER=restore -e POSTGRES_PASSWORD=restore -e POSTGRES_DB=ustoiman postgres:16-alpine
   until docker exec ustoiman-restore-db pg_isready -h 127.0.0.1 -U restore -d ustoiman; do sleep 1; done
   ```

   Последняя команда ждёт, пока база запустится: `accepting connections`.

   Пароль `restore` — только для этой временной базы на вашем компьютере, это не секрет.
3. Список копий и восстановление последней:

   ```bash
   docker run --rm --env-file ~/ustoiman-age/backup.env ustoiman-backup python3 /opt/ustoiman-backup/backup/s3_backup.py list
   docker run --rm --network ustoiman-restore --user "$(id -u):$(id -g)" --env-file ~/ustoiman-age/backup.env -e PGPASSWORD=restore -v ~/ustoiman-age:/keys:ro -e AGE_IDENTITY_FILE=/keys/identity.txt ustoiman-backup restore.sh latest postgresql://restore@ustoiman-restore-db:5432/ustoiman
   ```

   `--user` запускает восстановление от вашего пользователя, поэтому ключ остаётся с правами `600`. Ожидается последняя строка `restore: done. alembic revision ..., ... tables, ... users`.
4. Схема базы на последней версии и сайт работает на восстановленной базе:

   ```bash
   docker build -t ustoiman-app-check .
   KEY=$(openssl rand -hex 32)
   DB=postgresql+psycopg://restore:restore@ustoiman-restore-db:5432/ustoiman
   docker run --rm --network ustoiman-restore -e SECRET_KEY=$KEY -e DATABASE_URL=$DB ustoiman-app-check alembic current
   docker run --rm --network ustoiman-restore -e SECRET_KEY=$KEY -e DATABASE_URL=$DB ustoiman-app-check alembic heads
   docker run -d --name ustoiman-restore-app --network ustoiman-restore -p 127.0.0.1:8000:8000 -e SECRET_KEY=$KEY -e DATABASE_URL=$DB ustoiman-app-check
   sleep 10; curl -s http://127.0.0.1:8000/health/ready; echo
   docker exec ustoiman-restore-db psql -U restore ustoiman -c "select count(*) from users"
   ```

   - `alembic current` и `alembic heads` показывают один и тот же номер с `(head)`.
   - `/health/ready` отвечает `{"status":"ok","database":"ok"}`.
   - Число пользователей похоже на настоящее. На сервере его можно посмотреть так: `docker compose -f compose.prod.yml --env-file .env.prod exec db sh -c 'psql -U "$POSTGRES_USER" "$POSTGRES_DB" -c "select count(*) from users"'`.
5. Уборка (восстановленная база содержит настоящие данные — не оставляйте её):

   ```bash
   docker rm -f ustoiman-restore-app ustoiman-restore-db
   docker network rm ustoiman-restore
   ```

6. Запишите дату проверки (например, в заметку рядом с ключом). Если что-то не сработало — запуск не закончен, сообщите разработчику.

## 13. Повседневная работа: обновления, откат, резервные копии

### 13.1 Команды `docker compose` на сервере

Любая ручная команда `docker compose` на сервере выполняется из `~/ustoiman` и **всегда** с двумя флагами:

```bash
docker compose -f compose.prod.yml --env-file .env.prod <команда>
```

Без них Docker возьмёт файл для разработки или не найдёт пароль базы. Полезные:

```bash
docker compose -f compose.prod.yml --env-file .env.prod ps
docker compose -f compose.prod.yml --env-file .env.prod logs --tail 100 web
docker compose -f compose.prod.yml --env-file .env.prod logs --tail 100 bot
docker compose -f compose.prod.yml --env-file .env.prod logs --tail 100 worker
docker compose -f compose.prod.yml --env-file .env.prod restart web
```

### 13.2 Обновление сайта

1. Изменение проходит PR на GitHub, проверки зелёные, PR слит в `main`.
2. На сервере:

   ```bash
   cd ~/ustoiman
   ./deploy/deploy.sh
   ```

Скрипт берёт новый код, собирает образ, **делает резервную копию**, применяет миграции и только потом перезапускает службы. Если миграция или сборка падает, ничего не перезапускается: старые контейнеры продолжают работать, скрипт пишет `ERROR` и причину. Короткий перерыв (секунды) при перезапуске — нормально.

Если база остановлена, но её данные на сервере есть, скрипт сначала запускает `db` и делает копию; копию он пропускает только на совсем новом сервере, где данных базы ещё нет. После перезапуска он проверяет не только сайт, но и что `bot` и `worker` работают и не перезапускаются по кругу.

### 13.3 Обновление Caddy и Postgres

`deploy.sh` пересобирает образ сайта и образ копий (с новыми базовыми образами), но **не скачивает новые образы Caddy и Postgres**. Их обновляют отдельно, раз в один-два месяца, ночью:

```bash
cd ~/ustoiman
docker compose -f compose.prod.yml --env-file .env.prod run --rm --no-deps backup backup.sh
docker compose -f compose.prod.yml --env-file .env.prod pull caddy db
docker compose -f compose.prod.yml --env-file .env.prod up -d caddy db
docker compose -f compose.prod.yml --env-file .env.prod ps
```

- Так приходят исправления внутри тех же версий: `postgres:16-alpine` (последний 16.x) и `caddy:2.10.2-alpine`.
- Если PR изменил настройки Caddy (`deploy/Caddyfile`), `deploy.sh` сам проверяет их и перезапускает Caddy (перерыв в секунды).
- Новая версия Caddy (например 2.11) — это изменение строки `image:` в `compose.prod.yml` через PR.
- **Новая основная версия Postgres (17 и выше) так не делается**: данные надо переносить через копию и восстановление. Это отдельная задача для разработчика.
- Сервер: Ubuntu ставит обновления безопасности сам. Если после входа видите `*** System restart required ***`, выполните ночью `sudo reboot`: все службы поднимутся сами (`restart: unless-stopped`).

### 13.4 Откат

**Если сайт лежит прямо сейчас**, верните предыдущую версию:

```bash
cd ~/ustoiman
./deploy/deploy.sh --commit <номер предыдущей версии>
```

- Номер `deploy.sh` подсказывает сам, в сообщении об ошибке: `Roll back: ./deploy/deploy.sh --commit ...`. Список версий: `git log --oneline -5`.
- Скрипт собирает старую версию, делает резервную копию и переключает сайт. Данные и устройство базы он не меняет.
- **Если скрипт отказался** и назвал файлы `migrations/versions/...`, значит новая версия уже изменила базу. Остановитесь и передайте вывод разработчику. Разработчик либо подтвердит, что старая версия подходит (тогда добавьте `--allow-newer-schema`), либо пришлёт исправление.
- **Если среди названных файлов есть `..._0020_direct_requests.py`**, сначала скройте заявки, отправленные одному мастеру. Старая версия не знает этой отметки и показала бы их всем. Порядок важен:

  1. Остановите сайт, чтобы за это время не пришли новые такие заявки:

     ```bash
     docker compose -f compose.prod.yml --env-file .env.prod stop web bot worker
     ```

  2. Скройте заявки. Команда напечатает их номера, сохраните их:

     ```bash
     docker compose -f compose.prod.yml --env-file .env.prod exec db sh -c 'psql -U "$POSTGRES_USER" "$POSTGRES_DB" -c "UPDATE requests SET hidden_at = now() WHERE direct_only AND status = '"'open'"' AND hidden_at IS NULL RETURNING id"'
     ```

  3. Запустите `deploy.sh` с предыдущей версией, он снова включит сайт.
  4. Открывайте эти заявки в админке **только когда вернётся новая версия**. Если открыть раньше, их увидят все мастера.

**Потом уберите поломку из кода**, иначе следующий `deploy.sh` вернёт её:

- **В PR нет файлов `migrations/versions/`** (проверьте на вкладке «Files changed»): на GitHub нажмите «Revert» на странице PR, слейте и выполните `./deploy/deploy.sh`.
- **В PR есть такой файл: «Revert» не нажимайте.** Он удалит файл миграции, а база уже изменена, и следующий `deploy.sh` остановится с `MIGRATION FAILED`. Нужно исправление от разработчика.
- Если сломалась сама база (миграция испортила данные) — восстановление из копии, раздел 14.2.

### 13.5 Резервные копии: как следить

- Копия делается **каждую ночь в 03:00 по Душанбе** и перед каждым `deploy.sh`. Хранятся 14 дней, самая новая не удаляется никогда.
- **Раз в неделю** проверяйте:

  ```bash
  docker compose -f compose.prod.yml --env-file .env.prod ps backup
  docker compose -f compose.prod.yml --env-file .env.prod logs --tail 20 backup
  ```

  - `(healthy)` — последняя ночь прошла хорошо. **`(unhealthy)` — ночная копия не получилась** (в журнале будет `backup-loop: ERROR` и причина выше) **или последней удачной копии больше 26 часов** (ночь пропущена, например сервер перезагрузился около 03:00, или копия зависла). Состояние держится до следующей удачной ночи.
  - Список копий: `docker compose -f compose.prod.yml --env-file .env.prod run --rm --no-deps backup python3 /opt/ustoiman-backup/backup/s3_backup.py list`.
- **Автоматическое оповещение (советуем включить).** Бесплатный сервис ждёт сигнала от сервера каждую ночь и пишет вам, если копия не удалась или сигнала нет совсем (например, сервер выключен):
  1. Зарегистрируйтесь на healthchecks.io → **Add Check**: имя `UstoiMan backup`, расписание Cron `0 3 * * *`, часовой пояс `Asia/Dushanbe`, Grace Time 2 часа.
  2. В разделе Integrations подключите Telegram или оставьте почту.
  3. Скопируйте адрес вида `https://hc-ping.com/...` в `BACKUP_PING_URL` в `.env.prod`. Это секрет: с ним можно заглушить оповещение. Если сайт уже работает, выполните `docker compose -f compose.prod.yml --env-file .env.prod up -d backup`.
  4. Первый сигнал придёт после первой ночной копии. О сайте и людях сервис ничего не получает.
- Без оповещения еженедельная проверка обязательна.
- Раз в несколько месяцев повторяйте раздел 12.

## 14. Если что-то сломалось

### 14.1 Таблица

| Что видно | Вероятная причина | Что делать |
|---|---|---|
| `deploy.sh`: `MIGRATION FAILED` | ошибка в миграции | ничего не перезапущено, сайт работает на старой версии; передайте вывод разработчику |
| `deploy.sh`: `did not pass /health/ready` | новая версия не стартовала | `logs --tail 100 web` (раздел 13.1), откат (13.4) |
| `deploy.sh`: `the bot or the worker is not running` | `bot` или `worker` не стартовал (часто — не хватает настройки) | `logs --tail 100 bot worker`: журнал называет переменную; заполните её и снова `./deploy/deploy.sh`, иначе откат (13.4) |
| `deploy.sh`: `the database is stopped and did not start` | база не запускается | ничего не перезапущено, сайт работает на старой версии, если она жива; `logs --tail 100 db`, передайте разработчику |
| любая команда compose: `set ... in .env.prod` | переменная не заполнена | заполните её в `.env.prod` |
| страница «Доступ временно ограничен» с кнопкой «Продолжить» | с этого адреса кто-то сканировал сайт | нажмите «Продолжить» |
| страница «Доступ временно ограничен» без кнопки | сайт сканировали из этого самого браузера | подождите не больше часа или очистите cookie сайта; команда `bans lift` тут не поможет |
| «Доступ с вашего адреса временно закрыт» или «Вход по паролю … закрыт до …» | бан адреса | раздел 14.3 |
| `/admin/signin` показывает 404 | браузер не открывал секретную ссылку, или прошло 30 дней | откройте секретную ссылку снова (раздел 11.1) |
| `web` или `worker` перезапускаются, в журнале `SMTP_...`, `ADMIN_CODE_SECRET`/`ADMIN_ENTRY_KEY`/`BLOCKLIST_SECRET` или `R2_...` | production-проверка при старте: не хватает настройки | журнал называет переменную; заполните её и снова `./deploy/deploy.sh` |
| журнал `web`: `CLIENT_IP_HEADER` | переменная не пустая | очистите `CLIENT_IP_HEADER` в `.env.prod` |
| сайт не открывается, ошибка сертификата | A/AAAA не ведут на сервер или облако оранжевое | раздел 2; затем `restart caddy`; журнал `logs caddy` |
| `400 Invalid host header` | открывают не по `SITE_DOMAIN` | открывайте `https://ustoiman.tj` |
| письма не приходят | неверный SMTP-ключ, домен не подтверждён в Brevo, лимит 300 в день | журнал `web`/`worker`: `email not sent: <тип ошибки>`; Brevo → Transactional → Logs |
| письма попадают в спам | нет DKIM/DMARC | раздел 4, пункт 3 |
| бот молчит | неверный токен или секрет webhook, бот не запущен | `logs bot`; `restart bot`; проверьте, что токен от production-бота |
| нет уведомлений | `worker` не работает | `ps`, `logs worker` |
| фото не загружаются | токен R2 без доступа к хранилищу, неверный `R2_ENDPOINT` (нужен `.eu.`) | журнал `web`; раздел 3 |
| `backup` `(unhealthy)` | ночная копия не получилась или последней удачной больше 26 часов | `logs backup`: причина (токен, место, база); сделайте копию вручную (раздел 10.3, пункт 11) |
| диск заполнен | старые образы Docker | `docker image prune -f`; журналы ограничены сами (по 50 МБ на службу) |

Если непонятно — не пробуйте наугад: сохраните вывод `ps` и `logs --tail 200` нужной службы (проверьте, что в нём нет паролей) и передайте разработчику.

### 14.2 Восстановить базу на сервере из копии

Только если данные на сервере испорчены или потеряны. Закрытый ключ остаётся на вашем компьютере; к базе он подключается через SSH-туннель.

1. На сервере остановите всё, что пишет в базу, и узнайте адрес базы во внутренней сети:

   ```bash
   cd ~/ustoiman
   docker compose -f compose.prod.yml --env-file .env.prod stop web bot worker backup
   docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' ustoiman-db-1
   ```

   Сайт в это время показывает ошибку — это ожидаемо.
2. На своём компьютере выберите копию (не обязательно `latest`: например, последнюю до поломки):

   ```bash
   docker run --rm --env-file ~/ustoiman-age/backup.env ustoiman-backup python3 /opt/ustoiman-backup/backup/s3_backup.py list
   ```

3. На своём компьютере, в **отдельном** терминале, туннель (оставьте его открытым):

   ```bash
   ssh -N -L 127.0.0.1:55432:<адрес базы из шага 1>:5432 ustoiman@<IPv4 сервера>
   ```

4. На своём компьютере восстановите. Пароль базы — `POSTGRES_PASSWORD` из `.env.prod` (из менеджера паролей); команда `read` спросит его, не показывая на экране.

   **Linux:**

   ```bash
   read -rs PGPASSWORD; export PGPASSWORD
   docker run --rm --network host --user "$(id -u):$(id -g)" --env-file ~/ustoiman-age/backup.env -e PGPASSWORD -v ~/ustoiman-age:/keys:ro -e AGE_IDENTITY_FILE=/keys/identity.txt ustoiman-backup restore.sh --force <ключ копии из шага 2> postgresql://ustoiman@127.0.0.1:55432/ustoiman
   unset PGPASSWORD
   ```

   **macOS** (Docker Desktop): `--network host` там не доходит до туннеля на `127.0.0.1` вашего компьютера. Уберите `--network host` и подключайтесь к `host.docker.internal`:

   ```bash
   read -rs PGPASSWORD; export PGPASSWORD
   docker run --rm --user "$(id -u):$(id -g)" --env-file ~/ustoiman-age/backup.env -e PGPASSWORD -v ~/ustoiman-age:/keys:ro -e AGE_IDENTITY_FILE=/keys/identity.txt ustoiman-backup restore.sh --force <ключ копии из шага 2> postgresql://ustoiman@host.docker.internal:55432/ustoiman
   unset PGPASSWORD
   ```

   `--force` заменяет содержимое базы содержимым копии (одной транзакцией: при ошибке база остаётся как была).
5. На сервере сначала доведите схему базы до текущего кода (старая копия может быть от более ранней версии), затем запустите службы и проверьте:

   ```bash
   docker compose -f compose.prod.yml --env-file .env.prod run --rm web alembic upgrade head
   docker compose -f compose.prod.yml --env-file .env.prod up -d
   docker compose -f compose.prod.yml --env-file .env.prod ps
   ```

   Если миграция падает, службы не запускайте и передайте вывод разработчику. Без `alembic upgrade head` новый код запустился бы на старой схеме. (Вместо этих команд можно выполнить `./deploy/deploy.sh`: он тоже применяет миграции перед запуском, но заодно забирает из git новый код, если он есть.)

   Затем `https://ustoiman.tj/health/ready`. Туннель закройте (Ctrl+C).

Всё, что было записано после выбранной копии, потеряно. Фото в R2 не восстанавливаются этим способом (в копиях только база, R-031).

### 14.3 Снять бан

Сайт сам банит адреса, с которых ищут чужие служебные страницы (весь сайт закрыт на 1 час) или подбирают пароли (закрыт только вход по паролю: на 1 час, потом на 24 часа, потом на 7 дней). Бан смотрит на адрес вместе с браузером: сосед с тем же адресом нажимает «Продолжить» и заходит, а кто последним входил в свой аккаунт с этого браузера, войдёт по паролю как обычно. Бан снимается сам. Раньше срока:

1. Узнайте IP-адрес заблокированного: он открывает `https://ifconfig.co` и присылает вам показанный адрес.
2. На сервере:

   ```bash
   cd ~/ustoiman
   docker compose -f compose.prod.yml --env-file .env.prod run --rm web python -m app.cli bans lift --ip <адрес>
   ```

   Сайт заметит это примерно через 10 секунд. Сколько банов сейчас: та же команда с `bans count`. Списка адресов нет: сайт хранит только их хэши.

**Не пускает по SSH** (много неудачных попыток): подождите час или зайдите из другой сети. Срочно: Hetzner Cloud → сервер → **Console**, войдите как `ustoiman` с паролем и выполните `sudo fail2ban-client unban <ваш адрес>`.

## 15. Проверка восстановления (запись локального теста)

Этот раздел — запись теста, который разработчик провёл 2026-12-03 (неделя 12, Task 4) на своём компьютере. Вместо R2 использовался MinIO (совместимое хранилище), ключи `age` — одноразовые. Тест проверил скрипты, шифрование, хранение 14 дней и `pg_restore`. **Он не заменяет раздел 12** на вашем настоящем R2.

- **Запуск:** 2026-12-03, ветка `week-12-launch`, Docker 29 / Compose 5.8.
- **Что проверялось:** production-скрипты и образ: `deploy/backup.sh`, `deploy/restore.sh`, `deploy/backup-loop.sh`, `deploy/backup/s3_backup.py`, `deploy/backup/Dockerfile`.
- **Образ:** `postgres:16-bookworm` с pg_dump 16.16, age 1.1.1 и boto3 1.26.27.
- **Тестовый стенд:** `compose.restore-test.yml`:
  - MinIO (сборка Chainguard RELEASE.2026-11-23, закреплена по digest: MinIO перестал публиковать образы на Docker Hub);
  - исходная и целевая базы `postgres:16-alpine` (16.15), обе в tmpfs;
  - без именованных томов, порты только на 127.0.0.1.

  Базы разработки и production не трогались.

### Результат

| Проверка | Результат |
|---|---|
| Копия заполненной базы (миграции до head, справочники, 3 пользователя с кириллическими именами) | OK: `db/ustoiman-20261202-205028.dump.age`, 149 048 байт, размер проверен после загрузки |
| Восстановление в новую пустую базу | OK, одной транзакцией |
| `alembic current` восстановленной базы = `alembic heads` | `0014 (head)` = `0014 (head)` |
| Число строк во всех 39 таблицах, исходная и восстановленная | совпадает (users 3, cities 65, specialties 70, synonyms 460…) |
| Сайт на восстановленной базе | `/health/ready` 200, `/` 200, поиск по-русски `/search` 200 |
| Неверный ключ `age` | отказ: `no identity matched any of the recipients`; код 1, целевая база пуста |
| Испорченный файл (изменён один байт в середине) | отказ: `failed to decrypt and authenticate payload chunk`; код 1, база пуста |
| Обрезанный файл (только первая половина) | отказ, та же ошибка; код 1, база пуста |
| Непустая целевая база без `--force` | отказ: `the target database is not empty (72 tables, views or sequences)…`; код 1, ничего не скачано |
| Непустая целевая база с `--force` | заменена: строка, добавленная после копии, исчезла, число строк снова как в исходной |
| Удаление старых: 16 поддельных ночных копий возрастом 0–15 дней и 2 ключа, которые не копии | удалены 2 самые старые (14 д 1 мин и 15 д 1 мин), 14 оставлены; `db/notes.txt` и `db/ustoiman-20000101-000000.dump` не тронуты; `--dry-run` показал те же 2 |
| Удаление, когда копии перестали делаться месяц назад (3 копии, все старше 14 дней) | удалены 2 старших, самая новая (2026-11-01) оставлена |
| Ночной цикл (`backup-loop.sh`, `BACKUP_AT` на две минуты вперёд) | см. «Расписание» ниже |

Неверный ключ или повреждённый файл отказывают до запуска `pg_restore`: `restore.sh` расшифровывает во временный файл и проверяет его `pg_restore --list`, прежде чем трогать целевую базу. Любая ошибка `age` заканчивается строкой `restore: ERROR: decryption failed: wrong age key, or the file is corrupt. Nothing was restored.`

### Команды

Из корня репозитория. Нужны Docker, `uv` и `psql`. `alembic` и `app.seed` запускаются на компьютере против исходной базы, потом `alembic current` и проверки сайта — против восстановленной.

```bash
C="docker compose -f compose.restore-test.yml"
# 1. Throwaway age key pair (never the real one). The container runs as uid 999, so the
#    throwaway identity file is made readable; a real key stays mode 600 (section 12 uses --user).
export AGE_KEY_DIR="$(mktemp -d)"
$C build backup
docker run --rm ustoiman-backup:restore-test age-keygen > "$AGE_KEY_DIR/identity.txt"
chmod 644 "$AGE_KEY_DIR/identity.txt"
export AGE_RECIPIENT="$(grep -o 'age1[0-9a-z]*' "$AGE_KEY_DIR/identity.txt" | head -1)"

# 2. MinIO, source and target databases (tmpfs).
$C up -d --wait

# 3. Seed the source: migrations, reference seed, a few rows.
export DATABASE_URL=postgresql+psycopg://restoretest:restoretest@127.0.0.1:55432/ustoiman
uv run alembic upgrade head && uv run python -m app.seed
PGPASSWORD=restoretest psql -h 127.0.0.1 -p 55432 -U restoretest ustoiman -c "INSERT INTO users
  (email, name, locale, terms_version) VALUES ('restore-a@example.test','Фарход Тест','ru','2026-11'),
  ('restore-b@example.test','Мавзуна Тест','tg','2026-11'), ('restore-c@example.test','Restore C','ru',NULL)"

# 4. Bucket (MinIO only; on R2 the owner creates it in the dashboard), backup, list.
#    (The bucket step is a short boto3 create_bucket call in the backup image, retried until
#    MinIO answers.)
$C run --rm -T backup backup.sh
$C run --rm -T backup python3 /opt/ustoiman-backup/backup/s3_backup.py list

# 5. Restore into the empty target, then compare.
$C run --rm -T backup restore.sh latest postgresql://restoretest:restoretest@db-target:5432/ustoiman
DATABASE_URL=postgresql+psycopg://restoretest:restoretest@127.0.0.1:55433/ustoiman uv run alembic current
uv run alembic heads
#    Row counts: one query over information_schema.tables with query_to_xml(count(*)) per table,
#    run on 55432 and 55433, outputs compared with cmp.

# 6. Failure cases.
#    Wrong key: a second throwaway key pair mounted instead of the real one.
export WRONG_KEY_DIR="$(mktemp -d)"
docker run --rm ustoiman-backup:restore-test age-keygen > "$WRONG_KEY_DIR/identity.txt"
chmod 644 "$WRONG_KEY_DIR/identity.txt"
$C run --rm -T -v "$WRONG_KEY_DIR:/wrongkey:ro" -e AGE_IDENTITY_FILE=/wrongkey/identity.txt \
  backup restore.sh latest postgresql://restoretest:restoretest@db-target:5432/wrongkey
#    Corrupt / truncated: the backup downloaded, one byte flipped (or cut in half), uploaded as
#    db/ustoiman-20200101-000001.dump.age and ...-000002.dump.age, then restored by key.
$C run --rm -T backup restore.sh db/ustoiman-20200101-000001.dump.age postgresql://restoretest:restoretest@db-target:5432/corrupt
#    Non-empty target: the first is refused, the second replaces the contents.
$C run --rm -T backup restore.sh latest postgresql://restoretest:restoretest@db-target:5432/ustoiman
$C run --rm -T backup restore.sh --force latest postgresql://restoretest:restoretest@db-target:5432/ustoiman
#    Pruning: 16 fake keys put with boto3 into a separate bucket, then
$C run --rm -T -e BACKUP_BUCKET=ustoiman-prune-test backup python3 /opt/ustoiman-backup/backup/s3_backup.py prune --dry-run
$C run --rm -T -e BACKUP_BUCKET=ustoiman-prune-test backup python3 /opt/ustoiman-backup/backup/s3_backup.py prune

# 7. Clean up: containers, tmpfs data, the test image, the throwaway keys.
$C --profile tools down -v --remove-orphans
docker rmi ustoiman-backup:restore-test
rm -rf "$AGE_KEY_DIR" "$WRONG_KEY_DIR"
```

### Вывод (сокращённо)

```text
$ docker compose -f compose.restore-test.yml run --rm -T backup backup.sh
backup: dumping ustoiman on db-source and encrypting
uploaded db/ustoiman-20261202-205028.dump.age (149048 bytes)
prune: 0 deleted, 1 backups kept (keep 14 days)
backup: done db/ustoiman-20261202-205028.dump.age

$ ... restore.sh latest postgresql://restoretest:***@db-target:5432/ustoiman
restore: backup db/ustoiman-20261202-205028.dump.age
downloaded db/ustoiman-20261202-205028.dump.age (149048 bytes)
restore: restoring into the target database (one transaction)
restore: done. alembic revision 0014, 39 tables, 3 users

$ uv run alembic current   (restored)  ->  0014 (head)
$ uv run alembic heads                 ->  0014 (head)
row counts: IDENTICAL (39 tables)
restored names: Фарход Тест / Мавзуна Тест / Restore C

$ ... restore.sh latest .../wrongkey          (second key pair)
age: error: no identity matched any of the recipients
restore: ERROR: decryption failed: wrong age key, or the file is corrupt. Nothing was restored.
[exit 1]   tables in wrongkey: 0

$ ... restore.sh db/ustoiman-20200101-000001.dump.age .../corrupt
age: error: failed to decrypt and authenticate payload chunk
restore: ERROR: decryption failed: wrong age key, or the file is corrupt. Nothing was restored.
[exit 1]   tables in corrupt: 0   (truncated copy: same error, exit 1, 0 tables)

$ ... restore.sh latest .../ustoiman           (already restored)
restore: ERROR: the target database is not empty (72 tables, views or sequences). Restore into a new empty database, or pass --force to replace its contents.
[exit 1]
$ ... restore.sh --force latest .../ustoiman
restore: done. alembic revision 0014, 39 tables, 3 users
row counts after --force: IDENTICAL; the row added after the backup: 0

$ ... s3_backup.py prune          (16 fake nightly keys + db/notes.txt + db/ustoiman-20000101-000000.dump)
deleted db/ustoiman-20261117-205020.dump.age
deleted db/ustoiman-20261118-205020.dump.age
prune: 2 deleted, 14 backups kept (keep 14 days)
16 keys left; 14 backups; others kept: ['db/notes.txt', 'db/ustoiman-20000101-000000.dump']

$ ... s3_backup.py prune          (only 2026-10-20, 10-25, 11-01)
deleted db/ustoiman-20261020-220000.dump.age
deleted db/ustoiman-20261025-220000.dump.age
prune: 2 deleted, 1 backups kept (keep 14 days)

smoke on the restored database: /health/ready 200, / 200, /search?q=сантехник 200
```

### Расписание

Выбрано: служба `backup` в compose с циклом ожидания (`deploy/backup-loop.sh`), а не cron на сервере. Почему:
- на сервере ничего не нужно настраивать, кроме Docker: нет crontab, который можно забыть;
- она перезапускается вместе со всем остальным и получает из compose только настройки копий, никогда не секреты сайта из `.env.prod`;
- её журнал — `docker compose ... logs backup`;
- неудачная ночь видна как `unhealthy` в `docker compose ... ps`;
- тот же образ делает копию перед каждым обновлением.

Душанбе живёт по UTC+5 весь год, поэтому 03:00 по Душанбе — это 22:00 UTC. Имена копий — по UTC.

Цикл запускался с `BACKUP_AT` на минуту-две вперёд:

```text
$ docker compose -f compose.restore-test.yml run -d --name rt-loop -e BACKUP_AT=01:54 backup
backup-loop: next backup at 2026-12-03 01:54 +05
backup: dumping ustoiman on db-source and encrypting
uploaded db/ustoiman-20261202-205400.dump.age (149048 bytes)
prune: 0 deleted, 3 backups kept (keep 14 days)
backup: done db/ustoiman-20261202-205400.dump.age
backup-loop: next backup at 2026-12-04 01:54 +05
/tmp/backup-status: ok ...                   docker stop: 215 ms (SIGTERM trap)

$ ... same, with -e PGPASSWORD=wrong
pg_dump: error: ... password authentication failed for user "restoretest"
backup: ERROR: pg_dump or age failed; nothing was uploaded
backup-loop: ERROR: tonight's backup failed, see the lines above
backup-loop: next backup at 2026-12-04 01:55 +05
/tmp/backup-status: failed ...               healthcheck command exit 1 -> unhealthy
```

Более ранний запуск цикла, первый после теста с испорченным файлом, удалил и два поддельных объекта с датой 2020 года. Они были старше 14 дней и не самые новые, так что это ожидаемый результат.

### Репетиция запуска (2026-12-31)

Разработчик прогнал весь production-набор на своём компьютере: настоящие `compose.prod.yml`, `deploy.sh`, Caddy, база, копии. Вместо R2, почты и Telegram были заменители с тестовым сертификатом, домен — `ustoiman.localhost`.

| Проверка | Результат |
|---|---|
| Первый `deploy.sh`, обновление, откат `--commit`, снова обновление | OK, перед каждым обновлением сделана копия |
| Проверки 10.3: https, `/health/ready`, HSTS, robots, база закрыта, подделанный X-Forwarded-For → `429` | OK |
| Письмо о регистрации через SMTP со STARTTLS, `/start` у бота через Caddy, фото через хранилище | OK |
| Ночная копия и оповещение `BACKUP_PING_URL`: удачная ночь и неудачная | OK |
| Восстановление по разделу 12 | OK |
| `server-setup.sh` в контейнере Ubuntu 24.04 (без настоящих ufw и Docker) | OK, повторный запуск безопасен |

Репетиция нашла и исправила: `deploy.sh` писал `is live`, когда бот падал по кругу; изменённый `Caddyfile` не применялся; вход на сервер по паролю мог остаться включённым; раздел 12 не ждал запуска базы.

**Не проверено без сервера и домена:** настоящий сертификат HTTPS, доставка писем Brevo, настоящий Telegram, вход через Google, IPv6 посетителей, настоящий R2.

## 16. Чек-лист запуска

- [ ] Сервер Hetzner CX22 в Германии, IPv4 и IPv6; домен `ustoiman.tj` (раздел 1).
- [ ] DNS в Cloudflare: A и AAAA с **серым** облаком; `media` подключён к хранилищу фото (разделы 2–3). Или запасной путь с `r2.dev` и правкой политики.
- [ ] Два хранилища R2 в **EU**, по токену на каждое, плюс токен «Read only» для проверки восстановления (раздел 3).
- [ ] Brevo: домен подтверждён (SPF, DKIM, DMARC), отправитель `no-reply@ustoiman.tj`, SMTP-ключ (раздел 4).
- [ ] Production-бот в BotFather, `/setdomain` (раздел 5). Клиент Google с адресом возврата `https://ustoiman.tj/auth/google/callback` (раздел 6).
- [ ] Сервер: `server-setup.sh` закончился `== done`, вход от `ustoiman` работает, Docker 27+, IPv6 (раздел 7).
- [ ] Hetzner Firewall включён; `check-ports.sh server` и `check-ports.sh outside` пишут `ports: OK` (разделы 7.4 и 10.3).
- [ ] Секретная ссылка в админку открывается, без неё `/admin/signin` — 404; ссылка в менеджере паролей (раздел 11.1).
- [ ] Ключ `age` создан на вашем компьютере, две копии закрытого ключа, на сервере только `age1...` (раздел 8).
- [ ] `.env.prod` на сервере, копия в менеджере паролей; `./deploy/env.sh check` пишет `env: OK`, `./deploy/env.sh live` — без `FAIL` (раздел 9).
- [ ] Оповещение о неудачной копии включено: `BACKUP_PING_URL` (раздел 13.5).
- [ ] `SENTRY_DSN` production задан (раздел 9).
- [ ] `caddy validate` прошёл; первый `./deploy/deploy.sh` закончился `is live` (раздел 10).
- [ ] Все проверки 10.3, в том числе подделанный X-Forwarded-For → `429` и IPv6-адрес посетителя виден.
- [ ] **Демо-данных нет.** Production стартует с пустой базой: только справочники и импорт CSV. Команда `python -m app.cli demo ...` в production отказывается работать (`demo accounts are never created or removed in production`). Данные со staging не переносятся.
- [ ] Админ создан, импорт CSV проверен на небольшом файле (раздел 11).
- [ ] Первая резервная копия есть, и **проверка восстановления на настоящем R2 пройдена** (разделы 10.3 пункт 11 и 12).
- [ ] Вы знаете, где смотреть копии (13.5), как откатиться (13.4) и что делать при поломке (14).
- [ ] Если адрес фото не `media.ustoiman.tj` или домен другой: текст политики (`facts.html`) исправлен и `TERMS_VERSION` поднят.
