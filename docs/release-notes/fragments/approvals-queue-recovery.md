## The approvals queue retries without refreshing unrelated panels

When the approvals queue is unavailable, operators can retry manually or
wait for the next poll. The dashboard refreshes the whole board once a
health check confirms that the server has recovered. This fixes a refresh
loop introduced with the read-only demo (#8331).
