# Team engineering context (example, not actual infrastructure)

## Scope and maintenance
Repository: example/order-service
Owner: platform engineering
Last reviewed: YYYY-MM-DD
Applies to: staging; specify production separately.

## Architecture and dependencies
- Cloud: GCP; compute: managed instance groups.
- Order service uses Cloud SQL PostgreSQL and RabbitMQ.
- Analytics is non-blocking for order processing.

## Build and deployment
- dependency_install, compile, unit_tests are separate steps.
- Database migrations precede deployment; these are not automatically retryable.
- Staging and production are isolated.

## Investigation guidance
- Compare the failed commit and previous successful comparable run.
- Check database networking, connection pools and dependency health when evidence warrants it.
- Runbook: runbooks/database.md.
- Escalate unresolved database issues to the backend owner; platform issues to platform engineering.

## Constraints
Do not include credentials, tokens, or private keys. This document is descriptive, not an authorization policy. Replace example facts with verified team information and review after architecture changes.
