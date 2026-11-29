variable "team_email_destination_id" {
  description = "Destino de correo del equipo ya verificado. Se conservan sus destinatarios."
  type        = string
}

resource "newrelic_notification_channel" "prod_warnings" {
  account_id     = var.newrelic_account_id
  name           = "PROD - Advertencias operativas por correo"
  type           = "EMAIL"
  product        = "IINT"
  destination_id = var.team_email_destination_id

  property {
    key   = "subject"
    value = "{{ issueTitle }}"
  }
}

resource "newrelic_alert_policy" "prod_warnings" {
  account_id          = var.newrelic_account_id
  name                = "snippet-searcher-prod-warnings"
  incident_preference = "PER_CONDITION_AND_TARGET"
}

resource "newrelic_workflow" "prod_warnings" {
  account_id            = var.newrelic_account_id
  name                  = "snippet-searcher-prod-warnings-equipo"
  enabled               = true
  muting_rules_handling = "DONT_NOTIFY_FULLY_MUTED_ISSUES"

  issues_filter {
    name = "Advertencias operativas de PROD"
    type = "FILTER"
    predicate {
      attribute = "labels.policyIds"
      operator  = "EXACTLY_MATCHES"
      values    = [tostring(newrelic_alert_policy.prod_warnings.id)]
    }
  }

  destination {
    channel_id            = newrelic_notification_channel.prod_warnings.id
    notification_triggers = ["ACTIVATED", "CLOSED"]
  }
}

locals {
  prod_lag = "filter(max(lag), WHERE aspect = 'stream' AND lagKnown = true AND samplerError = false)"
  prod_age = "filter(max(oldestEligibleSeconds), WHERE aspect = 'jobs' AND reaction = 'all' AND samplerError = false)"
  prod_operational_conditions = {
    consumer = {
      title       = "PROD - Consumidor de Redis detenido o atrasado"
      description = "Revisar lag conocido, trabajo elegible y errores del consumidor. Recupera al retomar el procesamiento y bajar el atraso."
      critical    = true
      query       = "SELECT clamp_max(${local.prod_lag}, 1) * ${local.prod_age} FROM SnippetBackgroundSample WHERE environment = 'prod' AND (aspect = 'stream' OR (aspect = 'jobs' AND reaction = 'all'))"
      threshold   = 300
    }
    outbox = {
      title       = "PROD - Publicador con eventos de outbox atrasados"
      description = "Revisar la publicación, los reintentos y la conexión a Redis. Recupera cuando baja la edad del pendiente más antiguo."
      critical    = false
      query       = "SELECT max(oldestPendingSeconds) FROM SnippetBackgroundSample WHERE environment = 'prod' AND aspect = 'outbox' AND samplerError = false"
      threshold   = 60
    }
    pending_ack = {
      title       = "PROD - Entregas de Redis pendientes de ACK"
      description = "Revisar entregas tomadas, reclamos y progreso del trabajo. Esta condición cubre mensajes que ya no forman parte del lag."
      critical    = false
      query       = "SELECT filter(count(*), WHERE pending > 0 AND oldestPendingIdleSeconds > 60) FROM SnippetBackgroundSample WHERE environment = 'prod' AND aspect = 'stream' AND groupExists = true AND samplerError = false"
      threshold   = 0
    }
    job = {
      title       = "PROD - Trabajo RUNNING sin progreso"
      description = "Revisar progreso persistido, lease y trazas de background. Recupera cuando el trabajo avanza o sale de RUNNING."
      critical    = false
      query       = "SELECT filter(count(*), WHERE state = 'RUNNING' AND stalestProgressSeconds > 60) FROM SnippetBackgroundSample WHERE environment = 'prod' AND aspect = 'jobs' AND samplerError = false"
      threshold   = 0
    }
    sampler_error = {
      title       = "PROD - Muestreador asíncrono con errores"
      description = "El muestreador responde, pero no entrega lecturas válidas. Identificar el aspecto y revisar Redis, PostgreSQL y logs de Snippets."
      critical    = false
      query       = "SELECT filter(count(*), WHERE samplerError = true) FROM SnippetBackgroundSample WHERE environment = 'prod'"
      threshold   = 0
    }
    disk = {
      title       = "PROD - Poco espacio libre en volumen observado"
      description = "Identificar el volumen y revisar crecimiento. Recupera con más de 15% disponible. No borrar datos de aplicación para ensayar."
      critical    = false
      query       = "SELECT 100 - min(availableBytes * 100 / totalBytes) FROM SnippetStorageSample WHERE environment = 'prod' AND totalBytes > 0 FACET service"
      threshold   = 85
    }
  }
  prod_operational_loss = {
    collector = {
      title      = "PROD - Colector Swarm sin muestras"
      query      = "SELECT count(*) FROM SnippetSwarmSample WHERE environment = 'prod'"
      expiration = 600
    }
    background = {
      title      = "PROD - Muestreador de trabajos sin resultados"
      query      = "SELECT count(*) FROM SnippetBackgroundSample WHERE environment = 'prod' AND aspect = 'outbox'"
      expiration = 300
    }
    redis = {
      title      = "PROD - Integración Redis sin muestras"
      query      = "SELECT count(*) FROM RedisSample WHERE environment = 'prod' OR label.environment = 'prod'"
      expiration = 300
    }
  }
}

resource "newrelic_nrql_alert_condition" "prod_operational" {
  for_each = local.prod_operational_conditions

  account_id                   = var.newrelic_account_id
  policy_id                    = each.value.critical ? var.prod_alert_policy_id : newrelic_alert_policy.prod_warnings.id
  type                         = "static"
  name                         = each.value.title
  description                  = each.value.description
  runbook_url                  = "https://github.com/JJT-INGSIS/snippet-searcher-infra/blob/dev/docs/observability/README.md"
  aggregation_method           = "event_flow"
  aggregation_window           = 60
  aggregation_delay            = 120
  fill_option                  = "none"
  violation_time_limit_seconds = 86400

  nrql {
    query = each.value.query
  }

  dynamic "critical" {
    for_each = each.value.critical ? [each.value] : []
    content {
      operator              = "above"
      threshold             = critical.value.threshold
      threshold_duration    = 300
      threshold_occurrences = "ALL"
    }
  }
  dynamic "warning" {
    for_each = each.value.critical ? [] : [each.value]
    content {
      operator              = "above"
      threshold             = warning.value.threshold
      threshold_duration    = 300
      threshold_occurrences = "ALL"
    }
  }
}

resource "newrelic_nrql_alert_condition" "prod_operational_loss" {
  for_each = local.prod_operational_loss

  account_id                   = var.newrelic_account_id
  policy_id                    = newrelic_alert_policy.prod_warnings.id
  type                         = "static"
  name                         = each.value.title
  description                  = "Revisar la VM y la ingesta antes de atribuir la ausencia a la aplicación. Recupera al recibir muestras nuevas."
  runbook_url                  = "https://github.com/JJT-INGSIS/snippet-searcher-infra/blob/dev/docs/observability/README.md"
  aggregation_method           = "event_flow"
  aggregation_window           = 60
  aggregation_delay            = 120
  expiration_duration          = each.value.expiration
  open_violation_on_expiration = true
  violation_time_limit_seconds = 86400

  nrql {
    query = each.value.query
  }
}
