# Sign in with ChatGPT for OpenSciDesk

This preview integration is for one owner running OpenSciDesk on their own
macOS or Linux machine or self-hosted VM. Use the same OS account, virtual
environment and data directory as the OpenSciDesk process. Keep the daemon
bound to loopback and restrict any reverse proxy to that owner. Team mode
disables plan authorization. For hosted, paid or multi-user deployments,
consult OpenAI's eligibility process. [OpenAI overview](https://developers.openai.com/siwc/token-sharing-open-source)

Install the optional `chatgpt-plan` extra in the runtime environment. From a
source checkout with a local project virtual environment:

```sh
uv sync --locked --inexact --extra chatgpt-plan
```

For a systemd installation, run the same command as the runtime environment's
maintainer on the VM with `UV_PROJECT_ENVIRONMENT=/opt/openscidesk/.venv`.
Use the actual environment path from the service definition.

## Browser on the OpenSciDesk machine

Run the login command with the daemon's data directory:

```sh
uv run --locked --extra chatgpt-plan openscidesk chatgpt-plan login --data-dir ~/.openscidesk
```

Review the request for **OpenSciDesk** in your browser, then select the ChatGPT
account and workspace and decide whether to allow ChatGPT plan usage. Terminal
output reports the resulting authorization status. It provides an account ID
that you can select later with `login --account ACCOUNT_ID`. Use `login --add`
to authorize another account or workspace for the same local owner. Use
`login --reconsent` to request plan permission again for an already saved
account. [OpenAI registration and sign-in](https://developers.openai.com/siwc/token-sharing-open-source/sign-in)

## Browser on another computer

From the **computer running your browser**, open an SSH terminal and run this
single command. Replace `owner@your-vm`, the service OS account, executable
and explicit data directory with those of your installation. This example
uses the paths from the example OpenSciDesk systemd service.

```sh
ssh -t -o ExitOnForwardFailure=yes -L 127.0.0.1:1455:127.0.0.1:1455 owner@your-vm 'sudo -u openscidesk /opt/openscidesk/.venv/bin/openscidesk chatgpt-plan login --data-dir /var/lib/openscidesk --port 1455 --no-browser'
```

SSH listens on port 1455 on your computer and forwards it to port 1455 on
the VM's loopback interface. The **VM** runs the login CLI as the same OS
account as the daemon. Open the printed `http://127.0.0.1:1455/start/…` link
on **your browser computer** while the SSH terminal stays open. The browser
goes to OpenAI for your consent and returns to
`http://127.0.0.1:1455/auth/callback`. SSH forwards that callback directly to
the VM. The VM exchanges the code, validates the tokens and owns their
storage and refreshes. If either port is occupied, choose the same unused
port in all three places in the SSH command.

Each attempt expires after five minutes. If the code expires during exchange,
the CLI prints a new local link for a fresh attempt. To cancel, close the
terminal command with Ctrl-C. The VM's callback listener closes when the
attempt ends, and SSH closes its forward at the end of the command.

This is OpenSciDesk's SSH-forwarded authorization workflow. No browser-side
token file, manual authorization-code copying or profile file transfer is
involved. If SSH port forwarding is inconvenient, run `--manual` instead:

```sh
openscidesk chatgpt-plan login --data-dir /var/lib/openscidesk --manual
```

Open the printed authorization URL in your local browser, accept consent, and
paste the final `http://127.0.0.1:1455/auth/callback?...` address-bar URL back
into the terminal (OpenSciDesk validates state, nonce, PKCE, and RS256 JWKS
signatures identically). In accordance with OpenAI's self-hosted VM guidance,
OpenSciDesk never copies or reuses credential files from other applications.
[OpenAI self-hosted VM guide](https://developers.openai.com/siwc/token-sharing-open-source/self-hosted-vms)

## Status and disconnect

Run these in the same runtime environment and under the same service account
as login. For a VM, use its data directory.

```sh
openscidesk chatgpt-plan status --data-dir /var/lib/openscidesk
openscidesk chatgpt-plan disconnect --data-dir /var/lib/openscidesk
```

The app stores each registration separately under
`<data-dir>/chatgpt-plan/` with owner-only permissions. The installation's
host ID persists across launches. Keep this directory outside projects,
shared volumes and sync folders. Treat the OS account and its local code as
trusted. Run login independently on each installation. Never copy this
directory or reuse credentials from other applications. The CLI prints
only local account identifiers and status.

Disconnect stops local use and tries to revoke the renewable session. If
revocation cannot be confirmed, finish the removal in ChatGPT settings.
Use [ChatGPT settings → Usage](https://chatgpt.com/settings/usage) to review
plan usage and permissions. [OpenAI accounts and sessions](https://developers.openai.com/siwc/token-sharing-open-source/profiles-and-sessions)

## Runtime contract

`plan_status(data_dir)` reads the local status without making network
requests. Its fields are `available`, `requires_authorization`, `status`,
`account_id`, and `accounts` (each entry has an `id` and `status`). A
connected status means that the active registration has a usable access
token or is eligible for refresh. `plan_access_token(data_dir)` returns
the validated bearer token, refreshing under a local process lock if
needed. It returns an empty string when it cannot supply a valid token.
Keep the bearer in the provider transport and use it only with the
OpenAI resource `https://api.openai.com/v1`. `disconnect_plan(data_dir)`
returns the public status plus `revocation_confirmed`.

[OpenAI token reference](https://developers.openai.com/siwc/token-sharing-open-source/token-reference)
