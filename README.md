Temporary Voice Channels Bot for Discord

A member joins the permanent voice channel ➕ Create Voice. The bot creates a temporary voice channel in the same category, assigns it the first available number (Citadelka 1, Citadelka 2, and so on), and moves the member into it. Once the last member leaves, the bot waits one second, checks whether the channel is empty, and deletes it if it is. The channel list is stored in rooms.sqlite3 and restored after a restart.

Updating the Running Bot

Press Ctrl+C in the PowerShell window where the bot is running. Copy voice_bot.py and custom_rooms.py from the new archive into the same folder where you ran the previous version. Confirm that you want to replace voice_bot.py. Keep using your existing token. Do not delete rooms.sqlite3 or .venv from the bot folder.

To rename your room, join it and enter /название in any text channel on the server. Select the bot's command, fill in the имя field, and press Enter.

Custom Voice Entry Channel
Create a second voice channel on your Discord server. Name it ➕ Custom to distinguish it from the temporary voice channel named Custom. Right-click the new entry channel and copy its ID.
Right-click the category containing ➕ Custom and open Edit Category → Permissions. Add your bot's role and grant it Manage Permissions (Manage Permissions / Manage Roles) and Send Messages. Make sure the bot also has View Channels, Manage Channels, Connect, and Move Members permissions in this category. Members must have permission to read message history so they can see the previously published control panel. You do not need to grant the bot Administrator permissions.
Start a single instance of the bot from its folder and provide both channel IDs, separated by a space. Replace both example numbers with your actual IDs. The first ID is the existing voice entry channel, and the second is the ➕ Custom channel.
powershell
.\.venv\Scripts\python.exe .\voice_bot.py 123456789012345678 987654321098765432

Enter the same token you used previously. PowerShell should display two lines showing the entry voice channels. Running the bot with just one ID still works if you only want one entry voice channel.

Joining ➕ Custom creates a temporary voice channel named Custom. If that channel is already occupied, the next ones will be named Custom 2, Custom 3, and so on. To open the control panel, hover over the temporary channel's name and click Open Chat on the right.

Close / Open Access controls whether members can join the room. Members who are already inside remain there. The owner retains access to the buttons, and when ownership is transferred, access passes to the new owner. Discord administrators can also join locked rooms.
Kick Member displays a list of members currently in the room. After selecting someone, the bot disconnects them from the voice channel. If the room is open, they can join again.
Only the current owner can use the buttons while they are in the room. When the owner leaves, ownership passes to the member who joined earliest among those still inside. If the former owner returns, they are placed at the end of the queue. The bot preserves the known queue across restarts. Discord does not provide the order in which members joined while the bot was offline.
1. Adding the Bot to Your Server
Create an application in the Discord Developer Portal.
Open the Bot tab and copy the token using Reset Token. You will enter it in the console when starting the bot. Your input will be hidden.
On the Installation tab, enable Guild Install and select Discord Provided Link in the Install Link field. Under Default Install Settings for Guild Install, add the bot scope and grant the following permissions: View Channels, Manage Channels, Connect, and Move Members. Save your changes.
Open the Install Link and select your server. The bot does not need Administrator permissions or privileged Gateway Intents.
Create a regular voice channel named ➕ Create Voice. Enable Discord Developer Mode under User Settings → Advanced, then right-click the voice channel and select Copy Channel ID.
2. Setup and Running the Bot

You will need Python 3.10 or newer. Extract the archive and open PowerShell in the folder containing voice_bot.py.

powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe .\voice_bot.py 123456789012345678


Replace 123456789012345678 with your entry voice channel ID and enter your token when prompted.

To run the bot on a VPS, you can provide the token through the DISCORD_TOKEN environment variable.

Run only one instance of the bot, and keep rooms.sqlite3 in the same folder as voice_bot.py so that room tracking is preserved between restarts.