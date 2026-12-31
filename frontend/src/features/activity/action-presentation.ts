import type { DashboardAction, DashboardProcessingResult } from "@/lib/dashboard"

export type ActivityLanguage = "en" | "ru"

const SYSTEM_LABELS: Record<string, readonly [string, string]> = {
  webhook: ["Webhook", "Вебхук"],
  radarr: ["Radarr", "Radarr"],
  sonarr: ["Sonarr", "Sonarr"],
  seerr: ["Seerr", "Seerr"],
  jellyfin: ["Jellyfin", "Jellyfin"],
  downloader: ["Downloader", "Загрузчик"],
  qbittorrent: ["qBittorrent", "qBittorrent"],
  transmission: ["Transmission", "Transmission"],
  deluge: ["Deluge", "Deluge"],
  rtorrent: ["rTorrent", "rTorrent"],
}

const ACTION_LABELS: Record<string, readonly [string, string]> = {
  verify_event_scope: ["Check deletion scope", "Проверка области удаления"],
  verify_source_parent: ["Find parent series", "Поиск родительского сериала"],
  resolve_movie: ["Find movie", "Поиск фильма"],
  resolve_series: ["Find series", "Поиск сериала"],
  resolve_media: ["Find request record", "Поиск записи запроса"],
  delete_hashes: ["Find related torrents", "Поиск связанных торрентов"],
  delete_hash: ["Remove torrent", "Удаление торрента"],
  delete_movie: ["Remove movie", "Удаление фильма"],
  verify_episode_removal: ["Verify episode file removal", "Проверка удаления файлов эпизодов"],
  verify_movie_removal: ["Verify movie folder removal", "Проверка удаления папки фильма"],
  delete_series: ["Remove series", "Удаление сериала"],
  delete_season_scope: ["Check season files", "Проверка файлов сезона"],
  delete_episode_scope: ["Check episode files", "Проверка файлов эпизода"],
  delete_episode_file: ["Remove episode file", "Удаление файла эпизода"],
  unmonitor_episodes: ["Stop episode monitoring", "Отключение наблюдения за эпизодами"],
  unmonitor_season: ["Stop season monitoring", "Отключение наблюдения за сезоном"],
  cleanup_movie: ["Clean up movie requests", "Очистка запросов фильма"],
  cleanup_series: ["Clean up series requests", "Очистка запросов сериала"],
  cleanup_season: ["Clean up season requests", "Очистка запросов сезона"],
  cleanup_episode: ["Clean up episode requests", "Очистка запросов эпизода"],
  delete_request: ["Remove request", "Удаление запроса"],
  update_request: ["Update request", "Обновление запроса"],
  delete_issue: ["Remove issue", "Удаление обращения"],
  delete_media: ["Remove media record", "Удаление записи медиатеки"],
  delete_item: ["Remove library item", "Удаление из медиатеки"],
  check_jellyfin_catalogue: ["Check the library catalogue", "Проверка медиатеки"],
  correlate_manual_deletion: ["Match manual cleanup", "Связь с ручной очисткой"],
}

const JELLYFIN_OUTCOME_COPY: Record<string, readonly [string, string]> = {
  jellyfin_catalogue_pending: ["The item is still listed in Jellyfin. The catalogue updates during a library scan.", "Запись ещё видна в Jellyfin. Медиатека обновится при сканировании."],
  jellyfin_catalogue_unverified: ["CleanArr could not check the Jellyfin catalogue.", "CleanArr не смог проверить медиатеку Jellyfin."],
  jellyfin_delete_outcome_unknown: ["Jellyfin’s delete response was lost. CleanArr could not confirm that the item is absent.", "Ответ Jellyfin на удаление потерян. CleanArr не смог подтвердить отсутствие записи."],
  jellyfin_absent_after_response_loss: ["Jellyfin’s delete response was lost. A later check confirmed the item is absent from the catalogue.", "Ответ Jellyfin на удаление потерян. Повторная проверка подтвердила отсутствие записи в медиатеке."],
}

const JELLYFIN_REFRESH_COPY: Record<string, readonly [string, string]> = {
  requested: ["Jellyfin received the scan request. The catalogue can take time to update.", "Jellyfin принял запрос на сканирование. Обновление медиатеки может занять время."],
  not_verified: ["The scan request was skipped because file removal or the Jellyfin path could not be verified.", "Запрос сканирования пропущен. Не удалось подтвердить удаление файлов или путь в Jellyfin."],
  unavailable: ["CleanArr could not confirm that Jellyfin received the scan request.", "CleanArr не смог подтвердить, что Jellyfin получил запрос на сканирование."],
}

const JELLYFIN_TIMEOUT_COPY: Record<string, readonly [string, string]> = {
  jellyfin_delete_outcome_unknown: ["The Jellyfin delete request timed out. CleanArr could not confirm that the item is absent.", "Истекло время ожидания ответа Jellyfin. CleanArr не смог подтвердить отсутствие записи."],
  jellyfin_absent_after_response_loss: ["The Jellyfin delete request timed out. A later check confirmed the item is absent from the catalogue.", "Истекло время ожидания ответа Jellyfin. Повторная проверка подтвердила отсутствие записи в медиатеке."],
}

const REASON_COPY: Record<string, readonly [string, string]> = {
  no_match: [
    "No single exact match was found in this service, so CleanArr safely skipped it.",
    "В этом сервисе не нашлось одного точного совпадения, поэтому CleanArr безопасно пропустил шаг.",
  ],
  ambiguous_match: [
    "Several records could match. CleanArr did not choose one automatically.",
    "Подходят несколько записей. CleanArr не стал выбирать одну автоматически.",
  ],
  shared_path: ["Torrent data overlaps another torrent; cleanup was blocked.", "Данные используются другой раздачей; очистка заблокирована."],
  sibling_scope_unknown: ["Another torrent has incomplete file metadata in this data location; cleanup was blocked until its scope can be verified.", "У другой раздачи в этой папке неполные сведения о файлах; очистка заблокирована до проверки её области данных."],
  torrent_closed: ["The torrent is closed in rTorrent. Open or resume it there, then refresh the deletion preview.", "Раздача закрыта в rTorrent. Откройте или возобновите её там, затем обновите предпросмотр удаления."],
  ownership_unverifiable: ["Exclusive ownership could not be verified; cleanup was blocked.", "Исключительное владение не подтверждено; очистка заблокирована."],
  conflicting_identifiers: ["Media identifiers disagree; cleanup was blocked.", "Идентификаторы материала противоречат друг другу; очистка заблокирована."],
  source_unverifiable: ["Jellyfin source absence could not be verified; cleanup was blocked.", "Отсутствие объекта Jellyfin не подтверждено; очистка заблокирована."],
  source_scope_incomplete: ["Jellyfin did not provide a valid season or episode number. Cleanup was skipped.", "Jellyfin не передал корректный номер сезона или эпизода. Очистка пропущена."],
  source_parent_unverifiable: ["CleanArr could not verify the parent series in Jellyfin. Cleanup was skipped.", "CleanArr не смог подтвердить родительский сериал в Jellyfin. Очистка пропущена."],
  missing_download_history: ["Arr history has no download hash to verify ownership. Cleanup was blocked.", "В истории Arr нет хеша загрузки для проверки владения. Очистка заблокирована."],
  pack_torrent: [
    "The torrent contains more content than this item and was kept.",
    "Торрент содержит не только этот материал, поэтому он сохранён.",
  ],
  shared_file: [
    "The file is shared with other media and was kept.",
    "Файл используется другими материалами, поэтому он сохранён.",
  ],
  seeding_policy: [
    "The configured seeding policy requires keeping this torrent for now.",
    "Настроенная политика раздачи пока требует сохранить этот торрент.",
  ],
  partial_request_retained: [
    "The request covers more episodes than this cleanup and was kept.",
    "Запрос охватывает больше эпизодов, чем текущая очистка, поэтому он сохранён.",
  ],
  no_partial_request_cleanup: [
    "This service cannot safely remove only the requested part, so the request was kept.",
    "Сервис не умеет безопасно удалить только выбранную часть, поэтому запрос сохранён.",
  ],
  authentication_failed: [
    "The service rejected CleanArr credentials. Check the connection settings and retry.",
    "Сервис отклонил учётные данные CleanArr. Проверьте подключение и повторите попытку.",
  ],
  downstream_error: [
    "The service did not finish the action. Check its availability before retrying.",
    "Сервис не завершил действие. Проверьте его доступность перед повтором.",
  ],
  source_still_present: [
    "The source item is still present, so dependent cleanup was not started.",
    "Исходный объект всё ещё существует, поэтому зависимая очистка не запускалась.",
  ],
  unsupported_event: [
    "This event type is not supported and no changes were made.",
    "Этот тип события не поддерживается, изменения не выполнялись.",
  ],
}

const STATUS_COPY = {
  en: {
    deleted: "The action completed successfully.",
    already_absent: "The record was already absent; no further change was needed.",
    dry_run: "The action was verified but only simulated in dry-run mode.",
    skipped: "The step was intentionally skipped without making a change.",
    ignored: "The event did not require this action.",
    failed: "The action failed and needs attention.",
  },
  ru: {
    deleted: "Действие успешно выполнено.",
    already_absent: "Запись уже отсутствовала, дополнительных изменений не потребовалось.",
    dry_run: "Действие проверено, но только смоделировано в тестовом режиме.",
    skipped: "Шаг намеренно пропущен без изменений.",
    ignored: "Для этого события действие не требовалось.",
    failed: "Действие завершилось ошибкой и требует внимания.",
  },
} as const

function localizedPair(language: ActivityLanguage, value: readonly [string, string] | undefined) {
  return value?.[language === "ru" ? 1 : 0]
}

export function actionTitle(action: DashboardAction, language: ActivityLanguage) {
  const system = localizedPair(language, SYSTEM_LABELS[action.system.toLowerCase()])
    ?? (language === "ru" ? "Сервис" : "Service")
  const actionName = localizedPair(language, ACTION_LABELS[action.action])
    ?? (language === "ru" ? "Безопасная обработка" : "Safe processing")
  return `${system} · ${actionName}`
}

export function jellyfinOutcomeDescription(result: DashboardProcessingResult | null, language: ActivityLanguage) {
  const action = result?.actions.find((entry) => jellyfinActionOutcome(entry, language))
  return action ? jellyfinActionOutcome(action, language) : undefined
}

export function actionDescription(action: DashboardAction, language: ActivityLanguage) {
  const jellyfinOutcome = jellyfinActionOutcome(action, language)
  if (jellyfinOutcome) return jellyfinOutcome
  const reason = action.reason ? localizedPair(language, REASON_COPY[action.reason]) : undefined
  if (reason) return reason
  if (action.action === "check_jellyfin_catalogue" && action.status === "already_absent") {
    return language === "ru" ? "Записи больше нет в медиатеке Jellyfin." : "The item is absent from the Jellyfin catalogue."
  }
  return STATUS_COPY[language][action.status]
}

function jellyfinActionOutcome(action: DashboardAction, language: ActivityLanguage) {
  if (action.system !== "jellyfin") return undefined
  const refreshOutcome = action.details.jellyfin_refresh_outcome
  if (action.status !== "already_absent" && typeof refreshOutcome === "string" && Object.hasOwn(JELLYFIN_REFRESH_COPY, refreshOutcome)) {
    return localizedPair(language, JELLYFIN_REFRESH_COPY[refreshOutcome])
  }
  if (!action.reason) return undefined
  const reason = action.reason
  const timeout = action.details.delete_outcome === "timeout" ? JELLYFIN_TIMEOUT_COPY[reason] : undefined
  return localizedPair(language, timeout ?? JELLYFIN_OUTCOME_COPY[reason])
}

export function actionSummaryLabel(status: string, count: number, language: ActivityLanguage) {
  const labels = language === "ru"
    ? { deleted: "выполнено", skipped: "безопасно пропущено", ignored: "не потребовалось", failed: "с ошибкой", already_absent: "уже отсутствовало", dry_run: "проверено в тестовом режиме" }
    : { deleted: "completed", skipped: "safely skipped", ignored: "not required", failed: "failed", already_absent: "already absent", dry_run: "checked in dry run" }
  const label = labels[status as keyof typeof labels] ?? (language === "ru" ? "других шагов" : "other steps")
  return `${count} ${label}`
}
