<?php
// Hardened Roundcube settings for klever.lol Mail behind Tailscale HTTPS.
$config['product_name'] = 'klever.lol Mail';
$config['use_https'] = true;
$config['ip_check'] = false;
$config['identities_level'] = 0; // Allow adding/sending from any minted @klever.lol alias.
$config['smtp_user'] = '%u';
$config['smtp_pass'] = '%p';
$config['show_images'] = 0; // Block remote tracking pixels by default.
$config['prefer_html'] = true;
$config['htmleditor'] = 0;
$config['enable_spellcheck'] = false;
$config['managesieve_host'] = 'stalwart';
$config['managesieve_port'] = 4190;
$config['managesieve_usetls'] = false;
$config['drafts_mbox'] = 'Drafts';
$config['sent_mbox'] = 'Sent';
$config['junk_mbox'] = 'Junk';
$config['trash_mbox'] = 'Trash';
$config['create_default_folders'] = true;
