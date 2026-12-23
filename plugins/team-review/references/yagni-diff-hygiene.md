# YAGNI and Diff Hygiene

Apply this baseline to the changed paths within the existing review roles.

- **Relative time.** Use a fixed or injected clock and derive timestamps from a base and the tested interval. Name meaningful limits and units. Use fixed calendar dates for calendar-specific behavior.
- **File discovery.** Use a directory or glob for open-ended file families in CI and scripts. Check that added and renamed files are picked up.
- **YAGNI.** Remove helpers, parameters, branches and abstractions introduced by the diff that serve no current caller or behavior.
- **Local style.** Read about 20 nearby lines. Match the file's comment language, test names and established patterns.
