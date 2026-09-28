job "${HOME_TV_NOMAD_JOB_NAME}" {
  datacenters = ["${HOME_TV_NOMAD_DATACENTER}"]
  type        = "service"

  constraint {
    attribute = "${node.class}"
    operator  = "regexp"
    value     = "${HOME_TV_NOMAD_NODE_CLASS_REGEX}"
  }

  group "home-tv" {
    count = 1

    network {
      mode = "host"

      port "http" {
        static = ${HOME_TV_PORT}
        to     = ${HOME_TV_PORT}
      }
    }

    volume "data" {
      type      = "host"
      source    = "${HOME_TV_VOLUME_DATA}"
      read_only = false
    }

    volume "transcodes" {
      type      = "host"
      source    = "${HOME_TV_VOLUME_TRANSCODES}"
      read_only = false
    }

    volume "movies" {
      type      = "host"
      source    = "${HOME_TV_VOLUME_MOVIES}"
      read_only = true
    }

    volume "tv" {
      type      = "host"
      source    = "${HOME_TV_VOLUME_TV}"
      read_only = true
    }

    volume "music" {
      type      = "host"
      source    = "${HOME_TV_VOLUME_MUSIC}"
      read_only = true
    }

    volume "downloads" {
      type      = "host"
      source    = "${HOME_TV_VOLUME_DOWNLOADS}"
      read_only = false
    }

    volume "subtitles" {
      type      = "host"
      source    = "${HOME_TV_VOLUME_SUBTITLES}"
      read_only = false
    }

    task "home-tv" {
      driver = "docker"

      config {
        image        = "${HOME_TV_IMAGE}"
        network_mode = "host"
        force_pull   = ${HOME_TV_FORCE_PULL}
        ports        = ["http"]
      }

      volume_mount {
        volume      = "data"
        destination = "/data"
        read_only   = false
      }

      volume_mount {
        volume      = "transcodes"
        destination = "/transcodes"
        read_only   = false
      }

      volume_mount {
        volume      = "movies"
        destination = "/data/movies"
        read_only   = true
      }

      volume_mount {
        volume      = "tv"
        destination = "/data/tv"
        read_only   = true
      }

      volume_mount {
        volume      = "music"
        destination = "/data/music"
        read_only   = true
      }

      volume_mount {
        volume      = "downloads"
        destination = "/downloads"
        read_only   = false
      }

      volume_mount {
        volume      = "subtitles"
        destination = "/subtitles"
        read_only   = false
      }

      env {
        HOME_TV_HOST                    = "0.0.0.0"
        HOME_TV_PORT                    = "${HOME_TV_PORT}"
        HOME_TV_SECRET_KEY              = "${HOME_TV_SECRET_KEY}"
        HOME_TV_OPEN_REGISTRATION       = "${HOME_TV_OPEN_REGISTRATION}"
        HOME_TV_ADMIN_USERS             = "${HOME_TV_ADMIN_USERS}"
        HOME_TV_DATA_DIR                = "/data"
        HOME_TV_TRANSCODE_DIR           = "/transcodes"
        HOME_TV_MOVIES_DIR              = "/data/movies"
        HOME_TV_TV_DIR                  = "/data/tv"
        HOME_TV_MUSIC_DIR               = "/data/music"
        HOME_TV_DOWNLOADS_DIR           = "/downloads"
        HOME_TV_SUBTITLES_DIR           = "/subtitles"
        HOME_TV_PROBE_ON_SCAN           = "${HOME_TV_PROBE_ON_SCAN}"
        HOME_TV_GENERATE_ART            = "${HOME_TV_GENERATE_ART}"
        HOME_TV_ENABLE_DIRECT_DOWNLOADS = "${HOME_TV_ENABLE_DIRECT_DOWNLOADS}"
        HOME_TV_REPAIR_DOWNLOAD_PERMISSIONS = "${HOME_TV_REPAIR_DOWNLOAD_PERMISSIONS}"
        HOME_TV_AUTO_QUEUE_PLAYBACK_CONVERSIONS = "${HOME_TV_AUTO_QUEUE_PLAYBACK_CONVERSIONS}"
        HOME_TV_PLAYBACK_CONVERSION_WORKERS = "${HOME_TV_PLAYBACK_CONVERSION_WORKERS}"
        HOME_TV_PLAYBACK_FFMPEG_THREADS = "${HOME_TV_PLAYBACK_FFMPEG_THREADS}"
        HOME_TV_WORKER_LEASE_SECONDS    = "${HOME_TV_WORKER_LEASE_SECONDS}"
        HOME_TV_WORKER_HEARTBEAT_SECONDS = "${HOME_TV_WORKER_HEARTBEAT_SECONDS}"
        HOME_TV_WORKER_MAX_ATTEMPTS     = "${HOME_TV_WORKER_MAX_ATTEMPTS}"
        HOME_TV_WORKER_PRIORITY_ORDER     = "${HOME_TV_WORKER_PRIORITY_ORDER}"
        HOME_TV_WORKER_SPEED_WEIGHTS      = "${HOME_TV_WORKER_SPEED_WEIGHTS}"
        HOME_TV_WORKER_THROUGHPUT_LIMITS  = "${HOME_TV_WORKER_THROUGHPUT_LIMITS}"
        HOME_TV_HLS_X264_PRESET         = "${HOME_TV_HLS_X264_PRESET}"
        HOME_TV_HLS_X264_CRF            = "${HOME_TV_HLS_X264_CRF}"
        HOME_TV_PUBLIC_URL               = "${HOME_TV_PUBLIC_URL}"
        HOME_TV_MAIL_PROVIDER            = "${HOME_TV_MAIL_PROVIDER}"
        HOME_TV_MAIL_FROM                = "${HOME_TV_MAIL_FROM}"
        HOME_TV_MAIL_POLL_SECONDS        = "${HOME_TV_MAIL_POLL_SECONDS}"
        HOME_TV_MAIL_MAX_ATTEMPTS        = "${HOME_TV_MAIL_MAX_ATTEMPTS}"
        RESEND_API_KEY                   = "${RESEND_API_KEY}"
        HOME_TV_SMTP_HOST                = "${HOME_TV_SMTP_HOST}"
        HOME_TV_SMTP_PORT                = "${HOME_TV_SMTP_PORT}"
        HOME_TV_SMTP_USERNAME            = "${HOME_TV_SMTP_USERNAME}"
        HOME_TV_SMTP_PASSWORD            = "${HOME_TV_SMTP_PASSWORD}"
        HOME_TV_SMTP_STARTTLS            = "${HOME_TV_SMTP_STARTTLS}"
        HOME_TV_SMTP_SSL                 = "${HOME_TV_SMTP_SSL}"
        OPENSUBTITLES_API_KEY           = "${OPENSUBTITLES_API_KEY}"
        OPENSUBTITLES_USERNAME          = "${OPENSUBTITLES_USERNAME}"
        OPENSUBTITLES_PASSWORD          = "${OPENSUBTITLES_PASSWORD}"
        SUBDL_API_KEY                   = "${SUBDL_API_KEY}"
        OMDB_API_KEY                    = "${OMDB_API_KEY}"
        TMDB_API_KEY                    = "${TMDB_API_KEY}"
        TMDB_READ_ACCESS_TOKEN          = "${TMDB_READ_ACCESS_TOKEN}"
        TMDB_BASE_URL                   = "${TMDB_BASE_URL}"
        TMDB_IMAGE_BASE_URL             = "${TMDB_IMAGE_BASE_URL}"
        HOME_TV_TVMAZE_ENABLED          = "${HOME_TV_TVMAZE_ENABLED}"
        TVMAZE_BASE_URL                 = "${TVMAZE_BASE_URL}"
        HOME_TV_MUSICBRAINZ_ENABLED     = "${HOME_TV_MUSICBRAINZ_ENABLED}"
        MUSICBRAINZ_BASE_URL            = "${MUSICBRAINZ_BASE_URL}"
        MUSICBRAINZ_USER_AGENT          = "${MUSICBRAINZ_USER_AGENT}"
        AI_API_URL                      = "${AI_API_URL}"
        AI_API_KEY                      = "${AI_API_KEY}"
        AI_API_MODEL                    = "${AI_API_MODEL}"
        HOME_TV_AI_CLASSIFICATION_ENABLED = "${HOME_TV_AI_CLASSIFICATION_ENABLED}"
        HOME_TV_AI_CLASSIFICATION_MAX_GROUPS = "${HOME_TV_AI_CLASSIFICATION_MAX_GROUPS}"
        HOME_TV_AI_CLASSIFICATION_BUDGET_SECONDS = "${HOME_TV_AI_CLASSIFICATION_BUDGET_SECONDS}"
      }

      service {
        name = "home-tv"
        port = "http"
        tags = ["media", "home-tv"]

        check {
          name     = "http"
          type     = "http"
          path     = "/healthz"
          interval = "15s"
          timeout  = "3s"
          port     = "http"
        }
      }

      resources {
        cpu    = ${HOME_TV_CPU}
        memory = ${HOME_TV_MEMORY}
      }
    }
  }
}
