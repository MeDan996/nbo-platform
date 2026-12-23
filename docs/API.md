# API

For scripts and assistants. An admin creates a token under **Administration → API
tokens**; production and dev have separate tokens. Send it with every request:

```
Authorization: Bearer nbo_...
```

| Request | Permission | What it does |
| --- | --- | --- |
| `GET /api/v1/issues?status=open` | `issues:read` | Lists issues, newest first. `status` is `open` (not done), `submitted`, `working_on` or `done`; leave it out for all. |
| `GET /api/v1/issues/{number}` | `issues:read` | One issue. |
| `GET /api/v1/issues/files/{id}` | `issues:read` | An attachment. Each issue lists its files with their `url`. |
| `POST /api/v1/issues` | `issues:write` | Reports an issue as the token's owner. JSON: `description`, `type` (`bug`, `change`, `feature`). |
| `POST /api/v1/issues/{number}/status` | `issues:write` | JSON: `status` (`submitted`, `working_on`, `done`). |

Errors are JSON: 401 `invalid_token` (wrong, expired or revoked, or its owner lost
staff access), 403 `missing_scope:...`.

The site keeps only a hash of each token, so a lost one cannot be recovered: revoke
it and create another. Never put a token in the repository, an issue or a chat.
