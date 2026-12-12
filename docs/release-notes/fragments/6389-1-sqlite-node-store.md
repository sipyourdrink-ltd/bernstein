## Cluster registrations keep a single worker ID across retries

The cluster registry now stores workers in SQLite and imports the legacy
`nodes.json` snapshot once. Cordoned and draining workers keep their status
across restarts. Overlapping registrations with the same nonempty name and
URL count the worker's capacity only once (#8239).
