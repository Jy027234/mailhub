# Include only in the private core.mailhub.internal TLS server.
# The gateway authenticates the short-lived user credential.
location = /agentctl/model-gateway/complete {
    access_log off;
    if ($request_method != POST) { return 405; }
    if ($args != "") { return 400; }
    if ($http_x_agentctl_key = "") { return 401; }

    resolver 127.0.0.11 valid=15s ipv6=off;
    resolver_timeout 3s;
    set $mailhub_agentctl agentctl:8080;
    proxy_pass http://$mailhub_agentctl/model-gateway/complete;
    proxy_pass_request_headers off;
    proxy_set_header Content-Type application/json;
    proxy_set_header X-Agentctl-Key $http_x_agentctl_key;
    proxy_connect_timeout 3s;
    proxy_read_timeout 120s;
    proxy_next_upstream off;
    proxy_cache off;
}

location = /agentctl { return 404; }
location ^~ /agentctl/ { return 404; }
