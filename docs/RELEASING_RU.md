# Выпуск релиза

[English](RELEASING.md) · [Русский](RELEASING_RU.md)

Заметки каждого релиза CleanArr публикуются на русском и английском языках. Один тег выпускает multi-architecture контейнер и нативные DEB/RPM-пакеты из одного коммита.

## Ветки

- В `main` находится код последней опубликованной стабильной версии. При
  начале разработки новой версии создайте `release/vX.Y.Z` от `origin/main`.
- Для каждой фичи, исправления, технической задачи или подготовки релиза
  создавайте рабочую ветку от целевой `release/vX.Y.Z` и направляйте PR
  в эту релизную ветку.
- Для хотфикса создайте новую `release/vX.Y.Z` для следующей patch-версии
  от последнего опубликованного стабильного тега. Разрабатывайте или
  переносите исправления через PR в эту ветку. Если исходный тег выпущен
  до перехода на эту схему, перенесите также изменения релизных workflow.
- После успешной публикации влейте релизную ветку с тегом в `main` через PR
  и проверьте, что содержимое `origin/main` совпадает с содержимым тега.
  Сохраните релизную ветку на коммите тега. Перенесите применимые хотфиксы
  в открытые ветки разрабатываемых версий через отдельные PR.

При переходе на эту схему создайте первую плановую релизную ветку от текущего
`origin/main`, чтобы включить уже влитые исправления. Синхронизируйте `main`
со стабильным тегом после публикации этой версии.

## Перенос хотфикса

После публикации хотфикса откройте PR синхронизации в каждую активную
релизную ветку, в истории которой ещё нет стабильного тега. Например,
для переноса `v2.1.1` в `release/v2.2.0`:

```bash
git fetch origin tag v2.1.1
git fetch origin release/v2.2.0
git switch -c codex/sync-v2.1.1-into-v2.2.0 FETCH_HEAD
git merge --no-ff --no-commit v2.1.1
```

Если Git обнаружит конфликты, разрешите их в рабочей ветке. Возьмите за
основу реализацию целевой версии и перенесите в неё исправленное поведение.
Сохраните версию пакета и API целевого релиза и обе заметки о выпуске.
В PR опишите, как адаптировали исправление, и прогоните регрессионные тесты
на результате слияния. Для изменений в удалении проверьте и исправленный
сценарий, и сохранение блокировки при неоднозначных данных.

Сделайте merge commit и откройте PR в `release/v2.2.0`. Для слияния PR
выберите **Create a merge commit**, чтобы опубликованный тег остался в
истории релизной ветки. Это нужно и в случае, когда исправление уже
реализовано в ней другим способом. После слияния проверьте ветку на GitHub:

```bash
git fetch origin release/v2.2.0
git merge-base --is-ancestor v2.1.1 FETCH_HEAD
```

## Подготовка

1. В `release/vX.Y.Z` измените версию в `backend/pyproject.toml` и `backend/src/cleanarr/api/app.py`.
2. Добавьте `docs/releases/vX.Y.Z.md` со строгой структурой:

```markdown
## Русский

### Изменения

- ...

## English

### Changes

- ...
```

3. Отправьте релизную ветку в GitHub и проверьте результат Quality gates на
   её итоговом коммите. Запустите Real-service compatibility для той же ветки
   и сверьте SHA запуска. Эта проверка включает digest-pinned real-service
   stack и репетицию upgrade/rollback из [матрицы совместимости](COMPATIBILITY_RU.md).
4. Зафиксируйте итоговый коммит после прохождения обязательных проверок.
   Получите явное разрешение на публикацию тега.

Для release candidate v2.0 запустите compatibility profile, доказывающий
сохранение существующих contracts normalized reads и pause/resume для всех
четырёх adapters, затем выполните upgrade с последней stable v1.1.0 до database
schema 6 и runtime configuration schema 4 и rollback через автоматически
созданный проверенный sidecar schema v3. Direct populated migration tests
v5-to-v6 и config-v3-to-v4 остаются отдельным evidence. Не называйте candidate
готовым, пока весь evidence не пройдёт из release commit.

## Публикация

```bash
git fetch origin release/vX.Y.Z
# Сверьте FETCH_HEAD с проверенным коммитом и двумя успешными запусками workflow.
git tag -a vX.Y.Z -m "CleanArr X.Y.Z" FETCH_HEAD
git push origin refs/tags/vX.Y.Z
```

После этого `.github/workflows/docker-release.yml`:

- запускает релизы последовательно через общую очередь репозитория;
- проверяет, что тег указывает на текущий HEAD ветки `release/vX.Y.Z`;
- проверяет, что тег последнего опубликованного стабильного GitHub Release
  входит в историю релизного коммита, и повторяет проверку перед публикацией
  контейнера и файлов GitHub Release на случай частичного перезапуска;
- блокирует публикацию, пока обычный quality suite и real-service
  compatibility/upgrade gate не пройдут из чистого checkout;
- собирает и публикует GHCR-образ для `linux/amd64` и `linux/arm64`;
- собирает DEB и RPM для `amd64` и `arm64` на нативных runner-ах;
- создаёт или обновляет GitHub Release из `docs/releases/vX.Y.Z.md`;
- прикладывает пакеты, SPDX JSON SBOM и `SHA256SUMS`;
- создаёт подписанные GitHub artifact attestations для release files и
  build/SBOM attestations для digest GHCR-образа.

Обязательный quality workflow завершается ошибкой при исправимых high/critical
уязвимостях dependencies или container, committed secrets и high/critical
ошибках deployment configuration, обнаруженных Trivy. Compatibility workflow
также обязан доказать опубликованную dependency matrix и rollback из backup.
Релиз нельзя публиковать в обход любого красного gate.

## Проверка скачанных артефактов

```bash
sha256sum --check SHA256SUMS
gh attestation verify cleanarr_X.Y.Z_amd64.deb -R mambastick/Cleanarr
gh attestation verify oci://ghcr.io/mambastick/cleanarr:X.Y.Z -R mambastick/Cleanarr
```

Checksum подтверждает соответствие файла release manifest. Attestation
дополнительно связывает digest артефакта или образа с этим репозиторием,
коммитом и build identity GitHub Actions. SPDX JSON files в release assets
описывают dependency sets контейнера и native packages.

Не переносите и не пересоздавайте опубликованный тег. Для восстановления публикации артефактов используйте ручной запуск с существующим тегом и предварительно убедитесь, что версия исходного кода совпадает.

## Ручное восстановление артефактов

```bash
gh workflow run docker-release.yml \
  --ref vX.Y.Z \
  -f release_tag=vX.Y.Z \
  -f publish=true
```

Команда пересобирает нативные пакеты из тега уже опубликованного GitHub Release.
Ручное восстановление публикует только нативные пакеты и их метаданные.
Сохраните и проверьте исходный digest контейнера и его attestations.
