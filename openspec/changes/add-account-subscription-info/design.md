## Design

Store the expiry as a nullable calendar date and the seller link as a nullable URL. The Accounts write permission governs the dedicated update endpoint. Accept absolute HTTP or HTTPS links without credentials and block updates to accounts scheduled for deletion.

Keep the metadata on the local account through token refresh and same-account reimport. The dashboard renders the seller shortcut beside the term, outside the row selection button, and uses the expiry date only for presentation and sorting.
