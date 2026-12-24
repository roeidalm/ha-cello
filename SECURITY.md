# Privacy and security

Keep your client registration value, session data and Home Assistant backups private. The setup flow sends your mobile number and SMS code directly to Cello. It stores the selected account identifier and session credentials in a Home Assistant config entry. The integration does not persist the phone number or SMS code. The optional registration file is read only during sign-in and can be removed after setup. Keep the original in a secure location.

Plate numbers, parking locations, timestamps and amounts appear in Home Assistant states, events and potentially history, traces and notifications. Restrict access to trusted users. A person who can invoke the parking actions can cause charges or end parking coverage. Never expose the actions to a public webhook.

Do not submit phone numbers, plates, location history, SMS codes, registration values, HTTP headers, raw API responses, unredacted screenshots or Home Assistant storage in an issue. Use synthetic values to reproduce an issue.

One-time and recurring parking plans are stored in a private Home Assistant Store with the vehicle, location, schedule, approved rates and linked HA user and mobile device IDs. Keep backups private. Only the approving account can list, edit or cancel its plans. Creating or editing a plan requires an active administrator. A schedule authorizes charges until it runs or is cancelled. Never assume the vehicle is still at the location.
