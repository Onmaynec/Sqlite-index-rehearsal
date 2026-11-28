# Security

The latest 0.x release receives security fixes. Use GitHub private vulnerability reporting when enabled, or open a minimal issue asking for a private disclosure channel without posting exploit details.

The source database is opened read-only; candidate indexes are built in private temporary copies. Do not run untrusted SQL or open untrusted database files on sensitive hosts. SQLite's parser and temporary storage are not a sandbox. Local copies can contain confidential rows and may remain after a process is killed. Reports expose query plans and identifiers but not returned row values or parameter arrays.
