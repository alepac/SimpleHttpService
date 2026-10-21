import json
import re
import xml.etree.ElementTree as ET
import time
import threading
import requests
import logging
from tinydb import TinyDB, Query

from datetime import datetime, timedelta


FILM_FIELDS = [
    "id",
    "title",
    "playbill_path",
    "playbill_mini_path",
    "length",
    "technologies"
]

OCCUPATION_FIELDS = [
    "busy",
    "total",
    "start",
    "theater_name"
]

SALE_FIELDS = [
    ("name","theater_name"),
    ("film_title", "title"),
    ("start", "start"),
    ("ends", "ends"),
    ("opens", "opens"),
    ("total_seats","total"),
    ("free_seats","free_seats"),
    ("now_entering","now_entering"),
    ("playbill_url", "playbill_mini_path"),
    ("matine","matine")

]

DATE_FIELDS = [
    "start",
    "ends",
    "opens"
]

def parse_iso_datetime(iso_str):
    try:
        # Parsing della stringa ISO
        dt = datetime.fromisoformat(iso_str)
        # Conversione alla timezone locale
        mytime = datetime.now().astimezone()
        local_tz = mytime.tzinfo
        dt_local = dt.astimezone(local_tz)

        # Estrazione di data e ora come stringhe
        date_str = dt_local.strftime("%d/%m/%Y")
        time_str = dt_local.strftime("%H:%M")
        diff_minutes = int((dt_local - mytime).total_seconds() / 60)


        return date_str, time_str, diff_minutes
    except:
        return None, None, None  # La stringa non è in formato ISO valido


class Cinema:
    """
    Una classe per gestire il polling di un URL JSON, convertirlo in XML e renderlo disponibile.
    """
    def __init__(self, id, name, films_url, sale_url, logger, db_file, password, numero_sale, films_interval=60, sale_interval=60):
        """
        Inizializza l'istanza della classe.

        :param http_url: L'URL HTTP da cui leggere il JSON.
        :param logger: Un'istanza del logger da utilizzare per i messaggi.
        :param interval: L'intervallo di tempo in secondi tra una richiesta e l'altra.
        """
        self._id = id
        self._password = password
        self._numero_sale = numero_sale
        self.films_url = films_url
        self.sale_url = sale_url
        self.name = name
        self.logger = logger
        self.films_interval = films_interval
        self.sale_interval = sale_interval
        self.last_films_poll = None
        self.last_sale_poll = None
        self._filmsXml = None
        self._saleXml = None
        self._filmsJson = None
        self._thread = None
        self._running = False
        self._lock = threading.Lock()
        self._db = TinyDB(f'{db_file}.json')
        self._confFile = f'{db_file}_conf.json'
        self._Film = Query()
        self.custom_element = {
            "theater_name": self._handle_name_id,
            "name": self._handle_name_id
        }

    def _handle_name_id(self, name, json_data, parent):
        text = str(json_data)
        element = ET.SubElement(parent, name)            
        element.text = text        
        match = re.search(r'(\d+)$', text)
        if match:
            element = ET.SubElement(parent, f"{name}_id")            
            element.text = match.group(1)


    def _append_rss_elements(self, name, json_data, parent):
        if name == 'item' and parent.tag == 'item':
            element = ET.SubElement(parent, 'dummy')            
            element.text = ' '
        if isinstance(json_data, list):
            for data in json_data:
                item = ET.SubElement(parent, name)
                if isinstance(data, str):
                    item.text = data
                else:
                    self._append_rss_elements(name, data, item)
        elif isinstance(json_data, dict):
            for key, value in json_data.items():
                self._append_rss_elements(key,value,parent)
        elif name in self.custom_element:
            self.custom_element[name](name, json_data, parent)
        else:
            text = str(json_data)
            date, time, delta = parse_iso_datetime(text)
            if date and time:
                element = ET.SubElement(parent, name+"_date")            
                element.text = str(date)
                element = ET.SubElement(parent, name+"_time")            
                element.text = str(time)
                element = ET.SubElement(parent, name+"_delta")            
                element.text = str(delta)
            else:
                element = ET.SubElement(parent, name)            
                element.text = text


    def _convert_dict_to_rss(self, json_data, main):
        """
        Converte un JSON con un array di film in un feed RSS 2.0.
        """
        try:
            root = ET.Element("rss", version="2.0")
            channel = ET.SubElement(root, "channel")
            
            # Aggiungi i metadati del canale
            title = ET.SubElement(channel, "title")
            title.text = main
            description = ET.SubElement(channel, "description")
            description.text = f"Questa pagina è un estratto di {main}"
            
            data = json_data.get(main, [])
            self.logger.info(f"Trovati {len(data)} elementi")
            self._append_rss_elements( 'item', data, channel)
            
            # Restituisci il contenuto XML come stringa formattata
            return ET.tostring(root, encoding='unicode')

        except Exception as e:
            self.logger.error(f"Errore durante la conversione da JSON a RSS: {e}")
            # Restituisci un XML di errore in caso di fallimento
            return f'<rss><channel><item><error>{e}</error></item></channel></rss>'

    def _poll_data(self, source:str):
        if not source.startswith("http"):
            try:
                with open(source, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                self.logger.error(e)
                return None

        try:
            response = requests.get(source, timeout=5)
            response.raise_for_status()  # Solleva un'eccezione per errori HTTP (4xx o 5xx)
            
            return response.json()
            
        except requests.exceptions.RequestException as e:
            error_message = f"Errore durante la richiesta HTTP all'URL {source}: {e}"
            self.logger.error(error_message)
            return None
        except json.JSONDecodeError:
            error_message = f"Errore di decodifica JSON dalla risposta dell'URL {source}"
            self.logger.error(error_message)
            return None
        except Exception as e:
            error_message = f"Errore generico durante il polling: {e}"
            self.logger.error(error_message)
            return None

    def _flatern_sale(self, films):
        retval = []
        cinema = next(iter(films))
        for f in films[cinema]:
            id = next(iter(f))
            film = { "id": int(id), "cinema": self.name, "cinema_id": self._id}
            value = f[id]
            for field, oField in SALE_FIELDS:
                if oField in DATE_FIELDS:
                    film[oField] = datetime.fromisoformat(value[field]).isoformat()
                else:
                    film[oField] = value[field]
            retval.append(film)
        return retval
        

    def _flatern_film(self, films):
        retval = []
        for f in films:
            film = { "cinema": self.name, "cinema_id": self._id}
            for ffield in FILM_FIELDS:
                film[ffield] = f[ffield]
            for o in f["film_occupations"]:
                copy = film.copy()
                for ofield in OCCUPATION_FIELDS:
                    if ofield in DATE_FIELDS:
                        copy[ofield] = datetime.fromisoformat(o[ofield]).isoformat()
                    else:
                        copy[ofield] = o[ofield]
                retval.append(copy)
        return retval
    
    def _insertUpdate(self, data):
        self._db.update({'now_entering': None, 'vendibile': False})
        for film in data:
            film['vendibile'] = True
            found = self._db.search((self._Film.id == film['id']) & (self._Film.start == film['start']) & (self._Film.theater_name == film['theater_name']))
            if found:
                doc_id = found[0].doc_id
                self._db.update(film, doc_ids=[doc_id])
            else:
                self._db.insert(film)

    def _purgeDb(self):
        limite1 = (datetime.now() - timedelta(hours=24)).isoformat()
        limite2 = datetime.now().isoformat()
        self._db.remove(
            (self._Film.cinema_id == self._id) & (
                self._Film.start.test(lambda s: s < limite1) | # type: ignore
                self._Film.start.test(lambda s: s > limite2) # type: ignore
            )
        )


    def _poll_thread(self):
        """
        Il metodo che verrà eseguito nel thread separato.
        Effettua la richiesta HTTP, converte la risposta in XML e aggiorna la variabile.
        """

        while self._running:
            now = datetime.now()
            flat = []
            purgeNeeded = False
            if self.last_films_poll == None or ((now - self.last_films_poll).total_seconds()) > self.films_interval:
                self.last_films_poll = now
                data = self._poll_data(self.films_url)
                if data != None:
                    purgeNeeded = True
                    flat.extend(self._flatern_film(data['films']))
                    xml_data = self._convert_dict_to_rss(data, 'films')
                    with self._lock:
                        self._filmsXml = xml_data
                        self._filmsJson = json.dumps(data)
                    self.logger.info(f"Dati aggiornati dall'URL: {self.films_url}")
            if purgeNeeded or self.last_sale_poll == None or ((now - self.last_sale_poll).total_seconds()) > self.sale_interval:
                self.last_sale_poll = now
                data = self._poll_data(self.sale_url)
                if data != None:
                    flat.extend(self._flatern_sale(data))
                    xml_data = self._convert_dict_to_rss(data, self.name)
                    with self._lock:
                        self._saleXml = xml_data            
                    self.logger.info(f"Dati aggiornati dall'URL: {self.sale_url}")
            if len(flat) != 0:
                with self._lock:
                    if purgeNeeded:
                        self._purgeDb()
                    self._insertUpdate(flat)
            time.sleep(1)

    def start(self):
        """
        Avvia il thread di polling.
        """
        if self._thread is None or not self._thread.is_alive():
            self._running = True
            self._thread = threading.Thread(target=self._poll_thread, daemon=True)
            self._thread.start()
            self.logger.info("Thread di polling avviato.")
        else:
            self.logger.warning("Il thread è già in esecuzione.")

    def stop(self):
        """
        Arresta il thread di polling.
        """
        if self._thread and self._thread.is_alive():
            self._running = False
            self._thread.join()
            self.logger.info("Thread di polling arrestato.")
        else:
            self.logger.warning("Il thread non è in esecuzione.")
    
    def getDbConfigJson(self, ignoreMatineeFilter=False):
        with self._lock:
            data = {}
            db = self._db.search(self._Film.cinema_id == self._id)
            cfg = self.getStoredConfig()
            data['config'] = cfg
            if 'allowedTechnologies' in cfg and len(cfg['allowedTechnologies']) > 0:
                for film in db:
                    whitelist = []
                    for tech in film['technologies']:
                        if tech.strip().lower() in [x.lower() for x in cfg['allowedTechnologies']]:
                            whitelist.append(tech)
                    film['technologies'] = whitelist
            if not ignoreMatineeFilter and 'enableMatinee' in cfg and not cfg['enableMatinee']:
                data['db'] = []
                for film in db:
                    if 'matine' not in film or film['matine'] == False:
                        data['db'].append(film)
            else:
                data['db'] = db
            return data
        
    def getDbJson(self, ignoreMatineeFilter=False):
        return self.getDbConfigJson(ignoreMatineeFilter)['db']   
        
    def getStoredConfig(self):
            try:
                with open(self._confFile, 'r', encoding='utf-8') as f:
                    data = json.load(f) or {}
            except:
                data = {}
            return data

    def getParamsJson(self):
        with self._lock:
            data =  self.getStoredConfig()
            data['numeroSale'] = self._numero_sale
            return json.dumps(data)
        
    def forceDownload(self):
        self.last_films_poll = None
        
    def setParamsJson(self, content):
        with self._lock:
            data = json.loads(content)
            print(f'Received {data}')
            total_data = self.getStoredConfig()
            if "roomIndex" in data:
                if "roomsConfigs" not in total_data:
                    total_data["roomsConfigs"] = {}
                total_data["roomsConfigs"][str(data["roomIndex"])] = data["config"]
            else:
                total_data.update(data)
            with open(self._confFile, 'w', encoding='utf-8') as f:
                json.dump(total_data, f, indent=4, ensure_ascii=False)
            
    def getFilmsJson(self):
        """
        Restituisce il contenuto JSON aggiornato.
        """
        with self._lock:
            return self._filmsJson

    def getFilmsXml(self):
        """
        Restituisce il contenuto XML aggiornato.
        """
        with self._lock:
            return self._filmsXml
        
    def getSaleXml(self):
        """
        Restituisce il contenuto XML aggiornato.
        """
        with self._lock:
            return self._saleXml