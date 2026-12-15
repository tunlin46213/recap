# Pages Google asks for before it will verify the OAuth app

Verification for a sensitive scope wants three things on a domain you have verified in Search
Console: a homepage that explains the app, a privacy policy that names the app and the scope, and
terms. These are those pages.

    index.html    what the bot does, which scope it asks for and why
    privacy.html  what is stored, what is not done with it, how to get it deleted
    terms.html    whose responsibility the footage is
    logo.png      the same mark as the consent screen

The privacy policy promises `/deleteme`, and the bot implements it: the person's refresh token,
their stored recaps, their settings and their access are removed. Keep the two in step - a policy
that describes something the software does not do is worse than no policy.

Hosting: the domain has to be yours, but the hosting does not have to cost anything. Point your
own domain at GitHub Pages and the authorized domain is still yours, which is what the reviewer
looks at. A bare `*.github.io` address usually is not accepted.
