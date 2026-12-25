## 1. Backend

- [x] 1.1 Add NordVPN catalog parsing, host normalization, display naming, catalog fetch, and proxy probe helpers.
- [x] 1.2 Add detection, catalog, test, and import routes under `/api/settings/upstream-proxy/nordvpn` with matching permission gates and sanitized errors.
- [x] 1.3 Import selected servers as encrypted `https` port `89` endpoints with duplicate skipping and optional atomic pool creation.

## 2. Frontend

- [x] 2.1 Add NordVPN response/request schemas and API client functions.
- [x] 2.2 Add the NordVPN import dialog with detection, country catalog, search, selection, connection test, optional pool, and error copy.
- [x] 2.3 Add the **Import NordVPN** trigger to upstream proxy settings and refresh proxy admin data after import.
- [x] 2.4 Add English, Japanese, Korean, and Simplified Chinese locale entries.

## 3. Documentation

- [x] 3.1 Document upstream proxy configuration and NordVPN import in `docs/upstream-proxies.md` and the docs navigation.

## 4. Verification

- [x] 4.1 Unit tests cover catalog parsing, host validation, naming, probe classification, and catalog fetch failures.
- [x] 4.2 Integration tests cover detection, catalog errors, credential resolution, probe errors, import encryption, duplicate skipping, optional pools, and validation before writes.
- [x] 4.3 Frontend tests cover dialog loading, selection, search, testing, import, saved/typed credentials, error mapping, retry, and all-skipped imports.
- [x] 4.4 Update permission matrix/step-up declarations and run focused backend/frontend checks.
