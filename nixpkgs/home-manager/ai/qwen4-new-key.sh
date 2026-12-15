# qwen4-new-key <email>: create a colleague's user and key on the workstation
# cluster's LiteLLM gateway (docs/ai-setup.md, "Key for a colleague") and
# print a handover note to paste to them. Runs over the local-llm-tunnel with
# the master key from pass. The key is printed once and stored nowhere else.
# local-llm.nix prepends `lan_url=...` (from the private repo: the address
# colleagues use; not in this public repo).
set -euo pipefail

gateway="http://127.0.0.1:18083" # through local-llm-tunnel
models='["qwen4-35b-a3b","qwen4-35b-a3b-raw","qwen-image-2.1"]'

if [ $# -ne 1 ] || [[ ! "$1" =~ ^[a-z0-9._-]+@[a-z0-9.-]+\.[a-z]+$ ]]; then
  echo "usage: qwen4-new-key <email>   (lowercase, e.g. name.x@company.com)" >&2
  exit 2
fi
email="$1"
key_alias="${email%%@*}"

trap 'rm -f "${hdr:-}" "${keyhdr:-}"' EXIT
hdr=$(mktemp)
keyhdr=$(mktemp)
master=$(pass show workstation/qwen4-litellm-master-key | head -n1)
printf 'Authorization: Bearer %s\n' "$master" > "$hdr"
unset master

# Prints the response body on stdout; on an HTTP error prints it to stderr and fails.
api() {
  local out
  if ! out=$(curl -sS --fail-with-body --max-time "${QWEN4_NEW_KEY_TIMEOUT:-30}" -H @"$hdr" "$@"); then
    echo "gateway request failed ($gateway; is local-llm-tunnel running, is the master key right?):" >&2
    printf '%s\n' "$out" >&2
    return 1
  fi
  printf '%s\n' "$out"
}

# Refuse unless the gateway confirms there is no such user and no such key alias.
users=$(api "$gateway/user/list?user_email=$email&page_size=100")
if ! taken=$(jq -er --arg e "$email" \
  '.users | if type == "array" then map(select((.user_email // "" | ascii_downcase) == $e)) | length else error("no .users") end' \
  <<<"$users"); then
  echo "unexpected /user/list response; nothing created" >&2
  exit 1
fi
if [ "$taken" != 0 ]; then
  echo "$email already has a gateway user; nothing created" >&2
  exit 1
fi
keys=$(api "$gateway/key/list?key_alias=$key_alias&return_full_object=true&size=100")
if ! taken=$(jq -er --arg a "$key_alias" \
  '.keys | if type == "array" then map(select((.key_alias // "" | ascii_downcase) == $a)) | length else error("no .keys") end' \
  <<<"$keys"); then
  echo "unexpected /key/list response; nothing created" >&2
  exit 1
fi
if [ "$taken" != 0 ]; then
  echo "a key with alias $key_alias already exists; nothing created" >&2
  exit 1
fi

body=$(jq -n --arg e "$email" --arg a "$key_alias" --argjson m "$models" \
  '{user_email: $e, user_role: "internal_user", models: $m, key_alias: $a,
    auto_create_key: true, send_invite_email: false}')
half="the user may have been created without a usable key: check the console and delete it before retrying"
if ! resp=$(QWEN4_NEW_KEY_TIMEOUT=120 api "$gateway/user/new" -H 'Content-Type: application/json' -d "$body"); then
  echo "$half" >&2
  exit 1
fi
key=$(jq -r '.key // empty' <<<"$resp")
if [ -z "$key" ]; then
  echo "user/new returned no key; $half:" >&2
  jq 'del(.key)' <<<"$resp" >&2 || true
  exit 1
fi

printf 'Authorization: Bearer %s\n' "$key" > "$keyhdr"
if ! curl -sS --fail --max-time 30 -H @"$keyhdr" "$gateway/v1/models" | jq -e '.data | length > 0' >/dev/null; then
  echo "warning: created $key_alias but the key failed a /v1/models test" >&2
fi

echo "Created user $email (alias $key_alias). Handover note:" >&2
echo >&2
cat <<EOF
Qwen4 gateway (office LAN only)

API key:   $key
Base URL:  $lan_url/v1        (OpenAI-compatible)
           $lan_url           (Anthropic / Claude Code)
Models:    qwen4-35b-a3b        main chat/coding model (Thai/English output filter)
           qwen4-35b-a3b-raw    same model without the language filter
           qwen-image-2.1       image generation, evaluation only (Qwen Research License)

Quick test:
curl $lan_url/v1/chat/completions \\
  -H "Authorization: Bearer $key" \\
  -H "Content-Type: application/json" \\
  -d '{"model":"qwen4-35b-a3b","messages":[{"role":"user","content":"hello"}],"reasoning_effort":"none"}'

Claude Code:
export ANTHROPIC_BASE_URL=$lan_url
export ANTHROPIC_AUTH_TOKEN=$key
export ANTHROPIC_MODEL=qwen4-35b-a3b
export ANTHROPIC_DEFAULT_HAIKU_MODEL=qwen4-35b-a3b
export ANTHROPIC_DEFAULT_SONNET_MODEL=qwen4-35b-a3b
export ANTHROPIC_DEFAULT_OPUS_MODEL=qwen4-35b-a3b
export CLAUDE_CODE_SUBAGENT_MODEL=qwen4-35b-a3b

Notes: reasoning_effort can be none / low / high / xhigh. Leave it out to get the model's default.
Keep this key private; it is tied to your account.
EOF
