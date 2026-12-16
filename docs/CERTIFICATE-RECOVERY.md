# In-place certificate recovery

Protect pins the certificate of an adopted camera. Reissuing it with the
same private key changes its fingerprint, so copying a new PEM over the
live one can leave the camera disconnected.

In-place recovery is optional. If a new Protect record is acceptable,
remove the camera from Protect and use click-to-adopt again with a new
certificate and token file. With the certificate fix in #36, first-time
adoption generates the 2099 certificate when both paths are missing.
Use the manual recovery workflow below when you want to keep the same
camera identity and Protect record, including its settings and pairing.

The no-reset procedure was verified on Protect 7.4.119 with a proxy
presenting a G5 Pro profile. The interactive command requires a currently
valid device PEM and a local Protect account with permission to adopt the
camera and read its pairings. Use a console hostname in `--host` that matches
its HTTPS certificate. For a private CA, set `SSL_CERT_FILE` to the
independently trusted CA certificate before running the command.
The recovery endpoint is a private Protect API and may differ on other releases.

1. While the existing proxy is connected, run its usual command in a separate
   terminal with the original `--cert`, MAC, address and native model profile, and
   replace `--click-to-adopt TOKEN_FILE` with
   `--recover-certificate NEW_DIRECTORY`. Put the new option before the camera
   subcommand and provide a new path in persistent storage. For a container,
   run the recovery command on the same network and with access to the same
   persistent credential directory.
2. Sign in at the prompts and check the camera ID and MAC the helper displays.
   The helper records the camera's settings and Protect-reported pairings,
   and stages `client.pem` in the new mode-0700 directory. The replacement
   retains the private key and subject and adds the listener IP as a SAN.
3. Stop the proxy manually when prompted. The helper serves the original PEM
   and waits until Protect reports the existing camera is disconnected and
   eligible for recovery. Type `yes` to send `readopt?reset=false` to that
   record. The helper saves the controller-issued token in the new directory.
4. Start the proxy manually with the displayed PEM and token options and the
   same device identity. Press Enter in the recovery terminal to verify that
   the original record reconnected with the same camera settings and pairing
   relationships. Verify the streams before removing the old credentials.

The original PEM and token stay in place. If you decline the confirmation,
restart the proxy with those files. If recovery stalls after confirmation,
keep both credential sets and check which fingerprint Protect now expects
before restarting or retrying. The old PEM may stop working after Protect
pins the replacement.
