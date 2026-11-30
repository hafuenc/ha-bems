"""Combined annual energy, calendar boundaries and existing-item identity."""
from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace
import unittest
from zoneinfo import ZoneInfo

from custom_components.ha_bems.load_profile import load_forecast, load_settings
from custom_components.ha_bems.forecast import validate_forecast
from tests.test_importer import HABEMSConfigFlow, HABEMSOptionsFlow, Hass
from tests.test_flat_layout import FlatOptionsTests


def config(**overrides):
    return dict(annual_consumption_kwh=19500, load_profile='constant_base',
                standard_load_profile='G25', constant_load_percent=54,
                holiday_country='AT', holiday_subdivision='1', **overrides)


class CombinedCalculationTests(unittest.TestCase):
    def test_annual_total_for_regular_and_leap_year(self):
        zone=ZoneInfo('Europe/Vienna')
        for year,hours in [(2026,8760),(2028,8784)]:
            rows=load_forecast(config(),datetime(year,1,1,tzinfo=zone),zone.key,hours=hours)
            self.assertEqual(len(rows),hours*4+1)
            self.assertAlmostEqual(sum(row['energy_kwh'] for row in rows[:-1]),19500,places=4)
            self.assertAlmostEqual(sum(row['power_w']/4000 for row in rows[:-1]),19500,places=4)

    def test_combination_is_exact_sum_across_dst_and_year_boundary(self):
        zone=ZoneInfo('Europe/Vienna')
        for profile in ['H0','H25','G25']:
            for now in [datetime(2026,3,29,tzinfo=zone),datetime(2026,10,25,tzinfo=zone),datetime(2026,12,31,23,55,tzinfo=zone)]:
                settings=config();settings['standard_load_profile']=profile
                combined=load_forecast(settings,now,zone.key)
                shaped=load_forecast({**settings,'load_profile':profile},now,zone.key)
                constant=load_forecast({**settings,'load_profile':'constant'},now,zone.key)
                self.assertEqual(validate_forecast(combined,now),combined)
                for row,shape,base in zip(combined,shaped,constant):
                    self.assertAlmostEqual(row['power_w'],.54*base['power_w']+.46*shape['power_w'],places=5)
                    self.assertGreaterEqual(row['power_w'],0)

    def test_zero_and_full_constant_share_equal_existing_profiles(self):
        now=datetime(2026,11,30,tzinfo=ZoneInfo('Europe/Vienna'))
        for share,profile in [(0,'G25'),(100,'constant')]:
            settings=config();settings['constant_load_percent']=share
            self.assertEqual(load_forecast(settings,now,'Europe/Vienna'),
                             load_forecast({**settings,'load_profile':profile},now,'Europe/Vienna'))

    def test_invalid_component_or_energy_is_rejected(self):
        for field,value in [('constant_load_percent',-1),('constant_load_percent',101),
                            ('constant_load_percent',float('nan')),('constant_load_percent',float('inf')),
                            ('standard_load_profile','constant'),('annual_consumption_kwh',-1),
                            ('annual_consumption_kwh',float('nan'))]:
            settings=config();settings[field]=value
            with self.subTest(field=field,value=value),self.assertRaises(ValueError):
                load_settings(settings)


class CombinedFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_setup_and_legacy_options_keep_blend_editable(self):
        for flow in [HABEMSConfigFlow(),HABEMSOptionsFlow()]:
            flow.hass=Hass()
            if isinstance(flow,HABEMSOptionsFlow):
                flow.config_entry=SimpleNamespace(data={'module':'non_flexible_load',**config()},options={})
            form=await flow.async_step_load_profile(dict(name='Building',annual_consumption_kwh=19500,
                                                        load_profile='constant_base',holiday_country=''))
            self.assertEqual(form['step_id'],'load_base_profile')
            result=await flow.async_step_load_base_profile(dict(constant_load_percent=54,standard_load_profile='G25'))
            self.assertEqual(result['type'],'create_entry')
            self.assertEqual(result['data']['annual_consumption_kwh'],19500)
            self.assertEqual(result['data']['constant_load_percent'],54)
            self.assertEqual(result['data']['standard_load_profile'],'G25')

    async def test_bad_share_stays_editable_and_pure_profile_drops_blend_settings(self):
        flow=HABEMSOptionsFlow();flow.hass=Hass()
        flow.config_entry=SimpleNamespace(data={'module':'non_flexible_load',**config()},options={})
        await flow.async_step_load_profile(dict(annual_consumption_kwh=19500,load_profile='constant_base',holiday_country=''))
        result=await flow.async_step_load_base_profile(dict(constant_load_percent=101,standard_load_profile='G25'))
        self.assertEqual(result['errors'],{'base':'invalid_load_profile'})
        result=await flow.async_step_load_profile(dict(annual_consumption_kwh=19500,load_profile='G25',holiday_country=''))
        self.assertNotIn('constant_load_percent',result['data'])
        self.assertNotIn('standard_load_profile',result['data'])


class CombinedExistingItemTests(FlatOptionsTests):
    async def test_convert_existing_g25_item_preserves_id_and_other_items(self):
        identifier='unchanged-load-id'
        original={'title':'Lowergetikum load','data':{'module':'non_flexible_load','item_id':identifier,
                 'enabled':True,'annual_consumption_kwh':19500,'load_profile':'G25',
                 'holiday_country':'AT','holiday_subdivision':'1'}}
        other={'title':'Other load','data':{'module':'non_flexible_load','item_id':'other',
               'annual_consumption_kwh':3500,'load_profile':'H0','enabled':True}}
        self.root.data['items']={identifier:deepcopy(original),'other':deepcopy(other)}
        flow=self.flow()
        await flow.async_step_edit_item({'item_id':identifier})
        await flow.async_step_item_settings({'name':original['title'],'enabled':True})
        result=await flow.async_step_load_profile({'annual_consumption_kwh':19500,'load_profile':'constant_base','holiday_country':'AT'})
        self.assertEqual(result['step_id'],'load_base_profile')
        fields={str(k):k for k in result['data_schema'].schema}
        self.assertEqual(fields['standard_load_profile'].default(),'G25')
        self.assertEqual((await flow.async_step_load_base_profile({'constant_load_percent':54,'standard_load_profile':'G25'}))['step_id'],'load_region')
        await flow.async_step_load_region({'holiday_subdivision':'1'})
        saved=self.root.data['items'][identifier]
        self.assertEqual(set(self.root.data['items']),{identifier,'other'})
        self.assertEqual(saved['data']['item_id'],identifier)
        self.assertEqual(saved['title'],original['title'])
        self.assertEqual(saved['data']['annual_consumption_kwh'],19500)
        self.assertEqual(saved['data']['constant_load_percent'],54)
        self.assertEqual(self.root.data['items']['other'],other)
        edit=self.flow();await edit.async_step_edit_item({'item_id':identifier})
        form=await edit.async_step_item_settings({'name':original['title'],'enabled':True})
        self.assertEqual(form['step_id'],'load_profile')
        form=await edit.async_step_load_profile({'annual_consumption_kwh':19500,'load_profile':'constant_base','holiday_country':'AT'})
        fields={str(k):k for k in form['data_schema'].schema}
        self.assertEqual(fields['constant_load_percent'].default(),54)
