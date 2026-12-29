# Grafana OSS as the browser frontend: both stores are read through the read-only `telehealth_reader` role.
# Everything is provisioned from files, so the image is the whole configuration.
#
# `provisioning` is what compose runs (the two PostgreSQL data sources and the Track A dashboards).
# `provisioning-aws` is that plus a CloudWatch data source and the AWS operations dashboard; the AWS task
# selects it with GF_PATHS_PROVISIONING.
FROM grafana/grafana:13.3.2 AS stock
FROM stock

# The second provisioning directory starts as the stock one, so it has the empty plugins, alerting and
# access-control folders Grafana looks for and logs an error about when they are missing.
COPY --from=stock /etc/grafana/provisioning /etc/grafana/provisioning-aws
COPY provisioning /etc/grafana/provisioning
COPY provisioning /etc/grafana/provisioning-aws
COPY provisioning-aws /etc/grafana/provisioning-aws
COPY dashboards /etc/grafana/dashboards
COPY dashboards-aws /etc/grafana/dashboards-aws

# Business Charts (Apache ECharts in a panel): the "RHR 預測" dashboard draws a tooltip with bars and a heatmap with lines on
# top, which no stock panel does. Installed at build time at a pinned version, so a running Grafana never reaches the
# internet for it and a new plugin version is a reviewed change. It lives
# outside /var/lib/grafana, because compose mounts a volume there that would hide a plugin placed in it. It is signed by
# Grafana, so no GF_PLUGINS_ALLOW_LOADING_UNSIGNED_PLUGINS is set, and the panel's JavaScript is in the dashboard JSON.
# The directory is read-only at run time, so GF_PLUGINS_PREINSTALL_DISABLED below stops Grafana's own background install of
# its default plugins, which would fail there on every start.
USER root
ENV GF_PATHS_PLUGINS=/usr/share/grafana-plugins
RUN mkdir -p "$GF_PATHS_PLUGINS" \
 && grafana cli --pluginsDir "$GF_PATHS_PLUGINS" plugins install volkovlabs-echarts-panel 7.3.0 \
 && chown -R root:root "$GF_PATHS_PLUGINS" && chmod -R a+rX,go-w "$GF_PATHS_PLUGINS"
USER grafana

# Compose values; the AWS task overrides the hosts and sslmode. TELEHEALTH_READER_PASSWORD and the admin
# password are never baked in: they arrive as environment variables or secrets at run time.
ENV GF_SECURITY_ADMIN_USER=admin \
    GF_USERS_ALLOW_SIGN_UP=false \
    GF_USERS_ALLOW_ORG_CREATE=false \
    GF_SECURITY_COOKIE_SAMESITE=lax \
    GF_LOG_MODE=console \
    GF_AUTH_ANONYMOUS_ENABLED=false \
    GF_ANALYTICS_REPORTING_ENABLED=false \
    GF_ANALYTICS_CHECK_FOR_UPDATES=false \
    GF_ANALYTICS_CHECK_FOR_PLUGIN_UPDATES=false \
    GF_PLUGINS_PREINSTALL_DISABLED=true \
    GF_NEWS_NEWS_FEED_ENABLED=false \
    GF_SECURITY_DISABLE_GRAVATAR=true \
    GF_DASHBOARDS_DEFAULT_HOME_DASHBOARD_PATH=/etc/grafana/dashboards/insight.json \
    TELEHEALTH_GRAFANA_TELEMETRY_HOST=db:5432 \
    TELEHEALTH_GRAFANA_TELEMETRY_DB=telehealth \
    TELEHEALTH_GRAFANA_TELEMETRY_SSLMODE=disable \
    TELEHEALTH_GRAFANA_CONTROL_HOST=control-db:5432 \
    TELEHEALTH_GRAFANA_CONTROL_DB=telehealth_control \
    TELEHEALTH_GRAFANA_CONTROL_SSLMODE=disable \
    TELEHEALTH_AWS_REGION=ap-east-2
