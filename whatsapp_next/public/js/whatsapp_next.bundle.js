// whatsapp_next Desk bundle — loads the portable kit (whatsapp.ui) then the app-specific setup that
// maps kit API keys to this app's whitelisted methods. Nothing under `ui/` knows this app.

import "./ui/index.js";
import "./whatsapp_next_setup.js";
import "./desk/phone_formatter.js";
import "./desk/brand.js";
import "./desk/setup_redirect.js";
import "./desk/sidebar_wordmark.js";
import "./desk/icon_sizes.js";
import "./desk/form_send.js";
import "./desk/shell_v15.js"; // version-15 branch only
import "./desk/icons_v15.js"; // version-15 branch only
import "./screens/console.js";
import "./screens/messages.js";
import "./screens/numbers.js";
import "./screens/queue.js";
import "./screens/campaigns.js";
import "./screens/campaign/index.js";
import "./screens/picker_source_editor.js";
import "./screens/settings.js";
import "./screens/backup.js";
import "./screens/account_switch.js";
import "./screens/alerts.js";
import "./screens/hub.js";
import "./screens/function_spec.js";
import "./screens/templates.js";
import "./screens/notifications.js";
import "./screens/groups.js";
import "./screens/device_link.js";
