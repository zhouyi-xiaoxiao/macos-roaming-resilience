# Security Policy

Please report suspected vulnerabilities privately to the maintainer before public disclosure. Include a minimal reproduction, affected version, operating system, and impact. Do not include credentials, private hostnames, or personal data in reports.

The project does not collect telemetry. It can execute commands supplied by a user, so treat command arguments and recovery hooks as trusted local input. Commands are started from an argument list without a shell, and nothing received from the network is passed to them. The journal stores command arguments in plain text with mode 0600; pass secrets through the environment. Keep the journal, state and lock files in a directory that only you can write to, as the defaults are.
