# Lynn Young — logo

Drawn as vector so it stays sharp wherever it lands. The old logo was a raster
mockup of a badge: at the size the corner watermark actually uses (128 px) its
wordmark turned to mush, and the outer ring spent half the width on nothing.

    mark.svg        the badge. Monogram only - the name does not fit at 128 px
    lockup.svg      badge + LYNN YOUNG + MOVIE RECAP, for banners and the outro
    logo_600.png    drop-in replacement for brand/logo.png (corner watermark)
    logo_1024.png   large export
    avatar_800.png  YouTube channel picture (800x800 is what Google asks for)
    lockup_1600.png the lockup, for a thumbnail strip
    banner.svg      channel banner source
    banner.png      2560x1440 channel banner, upload this one

Colours: navy #323C66 → #111626, gold #FBEFCB → #B2833A → #F6E4B6.
Wordmark: Open Sans ExtraBold, tracked +5.

Editing the SVG: keep `gradientUnits="userSpaceOnUse"` on the gradients. A
vertical stroke has a zero-width bounding box, and an objectBoundingBox gradient
on one paints nothing - which is how the Y lost its stem twice while this was
being drawn.

## The banner

YouTube shows three different crops of one file. A TV shows all 2560x1440, a
desktop shows the middle 2560x423, and a phone shows only the middle 1546x423 -
so everything that has to be read lives inside that smallest box, with margin,
and the film sprockets sit far outside it where no phone will ever crop into
them. To check a change before uploading, crop the three bands out of banner.png:
2560x1440 whole, 2560x423+0+508 desktop, 1546x423+507+508 phone.

Upload: YouTube Studio -> Customization -> Branding -> Banner image.
