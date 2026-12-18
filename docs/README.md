# darbot docs

Start with the root [README](../README.md), then use these references:

- [Architecture](architecture.md): services, ports, browser governance, computers, components, plugins, knowledge, and security boundaries.
- [Configuration](configuration.md): environment variables and tenant package YAML.
- [Development](development.md): local setup, migrations, ports, and quality checks.
- [Coworkers](coworkers.md): durable Bot profiles, channels, visibility, deletion, and external AG-UI registration.
- [GitHub Copilot CLI runtime](copilot-cli.md): ACP, existing Copilot authentication and resources, session management, permissions, and the Copilot SDK extension boundary.
- [Sidepane layers](sidepane-layers.md): the composable desktop sidepane spec, its regions and layers, and how agent conversations collapse.
- [Idle learning](idle-learning.md) covers local training, routing, held-out exams and rollback.
- [Routines](routines.md): standing instructions a Bot runs on a schedule, the worker that fires them, and who they run as.
- Plugins, one connector per page — what an administrator registers, what each person consents to, and what the failures mean:
  - [Google Drive](plugins/google-drive.md)
  - [Notion](plugins/notion.md)
- [Deployment](deployment.md): the container, what is in the image, minimum sizes, and the platform notes.
- [Kubernetes](../charts/darbot/README.md): the Helm chart, what a cluster needs before it, and the values that differ per cloud.
- [Releasing](releasing.md): how a release is proposed, reviewed and published.

Do not include credential values, customer data, transcripts, or local-only notes in public docs.
