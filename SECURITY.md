# Security and privacy

PaperDesk handles model credentials, WeChat Official Account credentials, papers, notes, generated HTML, task logs, and delivery state. Treat all of those as local user data.

## Never commit

- Model API keys or key files (`*.key`, `.env`, `*.secret`, `*.pem`).
- WeChat AppID/AppSecret or access-token caches.
- `.sia/`, `work/`, `kernel/paperdesk/`, or any user's `~/.sia-paper` directory.
- Obsidian vaults, downloaded PDFs, generated reports, or task logs.
- Screenshots or logs containing request headers, authorization tokens, or private paper content.

The repository `.gitignore` is intentionally conservative, but inspect `git diff --cached` before every push.

## If a credential was exposed

1. Revoke/rotate it immediately at the model provider or WeChat console.
2. Remove it from local files and Git history before sharing a repository.
3. Check the affected account's access logs and drafts.
4. Report the incident privately to the maintainer; do not paste the secret into an issue.

## Reporting a vulnerability

Do not open a public issue with a secret or exploit details. Contact the repository maintainer through a private channel and include only sanitized reproduction details.
