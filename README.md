# Nest Talk

Experimentele Home Assistant-integratie: live beeld met terugpraten voor Nest-deurbellen en -camera's.
Maakt een extra camera naast de officiële Nest-integratie en verandert daar niets aan.

- Gebruikt de niet-officiële Google Home-dienst. Google kan die zonder aankondiging wijzigen.
- Getest tegen een nagebootste Google-dienst, nog niet tegen een echte deurbel.
- Vereist Home Assistant 2026.11 of nieuwer, HTTPS en de Labs-functie "Two-way audio".
- De inloggegevens zijn zo gevoelig als een wachtwoord. Gebruik een apart Google-account dat lid is van de woning.

Installatie: zet `custom_components/nest_talk` in `/config/custom_components/`, herstart en voeg "Nest Talk" toe.
Verwijderen: verwijder de integratie, daarna de map, en herstart.

Protocolkennis: homebridge-nest-accfactory (Apache-2.0) en tronikos/nest_legacy issue 121.
