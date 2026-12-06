# Activity Images v0.7.1

Maintenance release for the existing integration.

## Changes

- Improve queue continuity during reload, interruption and completion; preserve explicit retry and review behavior (#14, #20).
- Preserve consistent image-library mappings and committed operation results during transient refresh errors (#15).
- Improve native AI Task availability and fresh-image metadata, and use normalized title identity in candidate review (#17, #20).
- Reduce redundant cache/index and frontend work (#18).
- Align native CI with Home Assistant Core 2026.12.0 and Python 3.14.10 (#19).

The installer minimum remains Home Assistant 2026.11.0. The native test target is Core 2026.12.0 only. Existing configuration entries, entity identities, images, stored associations and prompt settings remain in place. The deferred manual-assignment behavior is unchanged.

## Upgrade and verification

Use the stable Marketplace release and preserve the existing configuration entry. Allow active generation and deletion work to settle before updating. Keep the previous release and verified restricted backups of the integration, image library and configuration. Restart Home Assistant as required. Check the loaded version, identities, library, queue and Repairs without starting paid generation. Do not replay an uncertain request.

Verification uses synthetic fixtures and the native Home Assistant contract. No new live provider, billing or production validation is claimed.
