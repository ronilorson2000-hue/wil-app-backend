"""
Blocage des adresses e-mail jetables (« temporaires »), utilisées pour créer des comptes en série.

La liste ci-dessous couvre les services les plus courants. Pour en ajouter sans toucher au code : variable d'environnement
BLOCKED_EMAIL_DOMAINS (domaines séparés par des virgules, ex. « exemple.com,autre.net »).
Un sous-domaine d'un domaine bloqué est bloqué aussi (promo.mailinator.com).
"""

import os

_DISPOSABLE = """
mailinator.com mailinator.net mailinator2.com maildrop.cc guerrillamail.com guerrillamail.net guerrillamail.org
guerrillamail.biz guerrillamail.de guerrillamailblock.com sharklasers.com grr.la pokemail.net spam4.me
10minutemail.com 10minutemail.net 10minutemail.org 10minemail.com 20minutemail.com 20minutemail.it 30minutemail.com
tempmail.com temp-mail.org temp-mail.io temp-mail.ru tempmail.net tempmail.dev tempmailo.com tempmailaddress.com
tempr.email tempinbox.com tempemail.net tmpmail.org tmpmail.net tmail.ws tmailor.com
yopmail.com yopmail.net yopmail.fr cool.fr.nf jetable.fr.nf nospam.ze.tc nomail.xl.cx mega.zik.dj speed.1s.fr courriel.fr.nf moncourrier.fr.nf monemail.fr.nf monmail.fr.nf
throwawaymail.com throwam.com trashmail.com trashmail.net trashmail.org trashmail.de trashmail.me trash-mail.com trash-mail.at wegwerfmail.de wegwerfmail.net wegwerfmail.org
getnada.com nada.email nada.ltd inboxkitten.com mail.tm mail.gw mohmal.com
dispostable.com disposablemail.com disposable-email.ml discard.email discardmail.com discardmail.de
fakeinbox.com fakemail.net fakemailgenerator.com mailnesia.com mailcatch.com mailforspam.com mailnull.com
emailondeck.com emailfake.com email-fake.com fakemailbox.com e4ward.com anonbox.net anonymbox.com
mytemp.email mytrashmail.com mt2014.com mt2015.com mintemail.com mailtemp.info mailtemp.net
33mail.com burnermail.io spamgourmet.com spamgourmet.net spambox.us spambog.com spambog.de spambog.ru spamex.com spamfree24.org spamhole.com
getairmail.com airmail.cc 0-mail.com 0815.ru 0clickemail.com 1secmail.com 1secmail.net 1secmail.org
tempail.com tempmailer.com tempmailer.de temporary-mail.net temporaryemail.net temporaryforwarding.com temporaryinbox.com
spoofmail.de sute.jp sogetthis.com soodonims.com sofort-mail.de rmqkr.net rcpt.at
dropmail.me emltmp.com mailpoof.com mailsac.com mailbox.in.ua mailtothis.com
harakirimail.com incognitomail.com incognitomail.net incognitomail.org instantemailaddress.com
jourrapide.com armyspy.com cuvox.de dayrep.com einrot.com fleckens.hu gustr.com rhyta.com superrito.com teleworm.us
lroid.com luxusmail.org lyricspad.net maileater.com mailexpire.com mailmoat.com mailzilla.com
mohmal.im mohmal.tech nwytg.net nospamfor.us objectmail.com onewaymail.com owlpic.com pjjkp.com
quickinbox.com receiveee.com safetymail.info selfdestructingmail.com sharedmailbox.org smashmail.de
snakemail.com sneakemail.com spamdecoy.net super-auswahl.de supermailer.jp tafmail.com techemail.com
tempomail.fr thankyou2010.com thisisnotmyrealemail.com tradermail.info trbvm.com trillianpro.com
twinmail.de uggsrock.com upliftnow.com vidchart.com viralplays.com walala.org
yepmail.net yourlifesucks.cf zehnminutenmail.de zippymail.info zoemail.com zoemail.net
emailtemporanea.com emailtemporanea.net emailtemporar.ro emailtemporario.com.br
correotemporal.org tempmailo.net temp-mail.live tempmail.plus tempmail.ninja tempmail.email
fexpost.com fexbox.org fexbox.ru mailbox92.biz maildim.com mailhub.pw mailhazard.com mailimate.com
guerrillamail.info guerrillamail.biz spam.la antispam24.de ihateyoualot.info imgof.com
emailsensei.com email60.com emailias.com emkei.cz fakemailz.com filzmail.com
inbox.testmail.app testmail.app moakt.com moakt.cc moakt.ws bccto.me chacuo.net
linshiyouxiang.net mailinator.org mailin8r.com wh4f.org zetmail.com byom.de
vomoto.com vpn.st waterisgone.com wuzup.net wuzupmail.net xemaps.com xents.com
    dcctb.com dispomail.eu duam.net
eelmail.com emailage.cf emailage.ga emailage.gq emailage.ml emailage.tk
hidemail.de  hulapla.de ieatspam.eu ieatspam.info ieh-mail.de
kasmail.com kaspop.com keepmymail.com killmail.com killmail.net klassmaster.com
koszmail.pl kurzepost.de lawlita.com letthemeatspam.com lifebyfood.com
link2mail.net litedrop.com lookugly.com lopl.co.cz lortemail.dk
mailfreeonline.com mailguard.me mailms.com mailnator.com mailquack.com
mailrock.biz mailscrap.com mailseal.de  mailsiphon.com mailslite.com
meltmail.com messagebeamer.de mierdamail.com ministry-of-silly-walks.de
  mypartyclip.de myphantomemail.com myspaceinc.com
neverbox.com no-spam.ws nobulk.com noclickemail.com nogmailspam.info
nomail2me.com nomorespamemails.com nonspam.eu nonspammer.de noref.in
nowmymail.com nurfuerspam.de oneoffemail.com onewaymail.com 
opayq.com ordinaryamerican.net otherinbox.com ourklips.com outlawspam.com
ovpn.to pancakemail.com plexolan.de politikerclub.de poofy.org
postacin.com  prtnx.com putthisinyourspamdatabase.com
 quickmail.nl regbypass.com rejectmail.com
rklips.com rppkn.com rtrtr.com s0ny.net  safersignup.de
sandelf.de saynotospams.com schafmail.de scootmail.com 
shiftmail.com shitmail.me   skeefmail.com
slaskpost.se slopsbox.com smellfear.com snkmail.com spamavert.com
spambob.com spambob.net spambob.org spamcero.com spamcon.org
spamcorptastic.com spamcowboy.com spamevader.com spamfighter.cf
spamherelots.com spamhereplease.com spamify.com spaminator.de spamkill.info
spaml.com spaml.de spammotel.com spamobox.com spamslicer.com spamspot.com
spamthis.co.uk spamthisplease.com spamtrail.com speed.1s.fr stuffmail.de
supergreatmail.com suremail.info teewars.org teleosaurs.xyz
""".split()


def _blocked() -> set[str]:
    extra = {d.strip().lower() for d in os.getenv("BLOCKED_EMAIL_DOMAINS", "").split(",") if d.strip()}
    return set(_DISPOSABLE) | extra


def is_disposable(email: str) -> bool:
    """Vrai si l'adresse appartient à un service d'e-mail jetable (ou à l'un de ses sous-domaines)."""
    if "@" not in email:
        return False
    domain = email.rsplit("@", 1)[1].strip().lower().rstrip(".")
    blocked = _blocked()
    parts = domain.split(".")
    return any(".".join(parts[i:]) in blocked for i in range(len(parts) - 1))
